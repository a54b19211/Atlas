"""M69 认药人核：一个写法的候选药和依据（出题、分条、提交时现算，不落表）。
候选最多 5 个，每个带来源和候选卡（名字、别名、编号、靶点、病）；只读，用索引过的单条 SQL 查名字，不载整套索引。
来源顺序：整名相同 > 去盐后相同 > 去掉剂量后相同 > 研发代号 > 别名。写法一边的依据沿用 evidence.sides_for。
预演：python -m core_engine.drug_link_view --tier 0 --report（只读，报带剂量那批能出候选的有几个）。
"""
import argparse
import json

from sqlalchemy import text

from core_engine import evidence as ev
from core_engine.objects import normalize_name

SQL_TIMEOUT = "30s"
MAX_CANDIDATES = 5
# 只说它怎么成了候选，不透露程序以前连过没有（候选不带推荐）；earlier 的显示文字按实际依据现算，见 _basis
SOURCE_TEXT = {"exact": "整名相同", "stripped": "去盐后相同", "earlier": "名字相近", "dose_stripped": "去掉剂量后相同", "dev_code": "编号相同", "alias": "别名里有这个写法"}
ORDER = ("exact", "stripped", "earlier", "dose_stripped", "dev_code", "alias")
_CACHE: dict[str, dict] = {}


def _timeout(conn):
    conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))


def _versions(conn) -> dict:
    from core_engine import drug_identity as di

    sv = di.skeleton_version(conn)
    return {"skel": sv["version_id"] if sv else None, "ncit": di.pubdb_version(conn, "ncit"), "chembl": di.pubdb_version(conn, "chembl")}


def lookup_names(conn, norms: list[str], ver: dict) -> list[dict]:
    """名字（normalize_name 之后）在底图别名、ChEMBL 名、NCI 名里的命中：{anchor, name, via: 'name'|'alias'}。"""
    norms = [n for n in dict.fromkeys(norms) if n]
    if not norms:
        return []
    out = []
    if ver["skel"]:
        for r in conn.execute(text(
                "SELECT a.node_id, n.name, a.alias_norm FROM atlas_skel_aliases a JOIN atlas_skel_nodes n ON n.version_id = a.version_id AND n.node_id = a.node_id "
                "WHERE a.version_id = :v AND a.alias_norm = ANY(:n) AND n.kind = 'drug' LIMIT 40"), {"v": ver["skel"], "n": norms}):
            out.append({"anchor": f"skeleton:{r[0]}", "name": r[1] or r[0], "via": "name" if normalize_name(r[1] or "") == r[2] else "alias", "norm": r[2]})
    if ver["chembl"]:
        for r in conn.execute(text(
                "SELECT c.chembl_id, m.pref_name, c.name_norm FROM atlas_chembl_names c LEFT JOIN atlas_chembl_molecules m ON m.version_id = c.version_id AND m.chembl_id = c.chembl_id "
                "WHERE c.version_id = :v AND c.name_norm = ANY(:n) LIMIT 40"), {"v": ver["chembl"], "n": norms}):
            out.append({"anchor": f"chembl:{r[0]}", "name": r[1] or r[0], "via": "name" if normalize_name(r[1] or "") == r[2] else "alias", "norm": r[2]})
    if ver["ncit"]:
        for r in conn.execute(text(
                "SELECT n.code, c.name, n.name_norm FROM atlas_ncit_names n LEFT JOIN atlas_ncit_concepts c ON c.version_id = n.version_id AND c.code = n.code "
                "WHERE n.version_id = :v AND n.name_norm = ANY(:n) LIMIT 40"), {"v": ver["ncit"], "n": norms}):
            out.append({"anchor": f"ncit:{r[0]}", "name": r[1] or r[0], "via": "name" if normalize_name(r[1] or "") == r[2] else "alias", "norm": r[2]})
    return out


def lookup_compact(conn, code: str, ver: dict) -> list[dict]:
    """研发代号去掉横杠空格后的写法，在 ChEMBL、NCI 的 compact 名里的命中。"""
    out = []
    if not code:
        return out
    if ver["chembl"]:
        for r in conn.execute(text("SELECT c.chembl_id, m.pref_name FROM atlas_chembl_names c LEFT JOIN atlas_chembl_molecules m ON m.version_id = c.version_id "
                                   "AND m.chembl_id = c.chembl_id WHERE c.version_id = :v AND c.name_compact = :k LIMIT 20"), {"v": ver["chembl"], "k": code}):
            out.append({"anchor": f"chembl:{r[0]}", "name": r[1] or r[0], "via": "name"})
    if ver["ncit"]:
        for r in conn.execute(text("SELECT n.code, c.name FROM atlas_ncit_names n LEFT JOIN atlas_ncit_concepts c ON c.version_id = n.version_id AND c.code = n.code "
                                   "WHERE n.version_id = :v AND n.name_compact = :k LIMIT 20"), {"v": ver["ncit"], "k": code}):
            out.append({"anchor": f"ncit:{r[0]}", "name": r[1] or r[0], "via": "name"})
    return out


def _from_identity(value: dict) -> list[dict]:
    """现有认药说法里留下的候选：撤回前连的（revoked_from）、原来对上后转候选的（candidate_of）、候选清单里的编号。名字空的稍后在卡里补。"""
    out = []

    def add(anchor, via):
        t = (anchor or {}).get("type")
        if t == "skeleton" and (anchor.get("node_ids") or []):
            out.append({"anchor": f"skeleton:{anchor['node_ids'][0]}", "via": via})
        elif t == "ncit" and anchor.get("code"):
            out.append({"anchor": f"ncit:{anchor['code']}", "via": via})
        elif t == "chembl" and anchor.get("chembl_id"):
            out.append({"anchor": f"chembl:{anchor['chembl_id']}", "via": via})
        elif t == "object" and anchor.get("object_id"):
            out.append({"anchor": f"object:{anchor['object_id']}", "via": via})

    rf = value.get("revoked_from") or {}
    add(rf.get("anchor"), "stripped" if rf.get("via") == "alias_stripped" else "name")
    add(value.get("candidate_of"), "name")
    for c in value.get("candidates") or []:
        if isinstance(c, dict) and c.get("kind") in ("skeleton", "ncit", "chembl", "object") and c.get("ref") and c.get("why_not_auto") != "spot_check_pending":
            out.append({"anchor": f"{c['kind']}:{c['ref']}", "via": "name"})
    return out


def _spans(spelling: str) -> list[str]:
    """写法（normalize 后）的连续 1–4 个词，长的在前，≤30 个。"""
    w = normalize_name(spelling or "").split()
    out = [" ".join(w[i:i + k]) for k in (4, 3, 2, 1) for i in range(len(w) - k + 1)]
    return [x for x in dict.fromkeys(out) if len(x) >= 3][:30]


_ALIAS_SQL = {
    "skeleton": ("SELECT alias_norm FROM atlas_skel_aliases WHERE version_id = :v AND node_id = :i AND alias_norm = ANY(:s) ORDER BY length(alias_norm) DESC LIMIT 1", "skel"),
    "chembl": ("SELECT name_norm FROM atlas_chembl_names WHERE version_id = :v AND chembl_id = :i AND name_norm = ANY(:s) ORDER BY length(name_norm) DESC LIMIT 1", "chembl"),
    "ncit": ("SELECT name_norm FROM atlas_ncit_names WHERE version_id = :v AND code = :i AND name_norm = ANY(:s) ORDER BY length(name_norm) DESC LIMIT 1", "ncit"),
}


def _spelling_alias(conn, kind: str, ref: str, ver: dict, spans: list[str]) -> str | None:
    """写法里整词出现的、这个药的别名（最长的一个，没有返回 None）。"""
    q = _ALIAS_SQL.get(kind)
    if not spans or not q or not ver[q[1]]:
        return None
    return conn.execute(text(q[0]), {"v": ver[q[1]], "i": ref, "s": spans}).scalar()


def _ncit_definition(conn, name: str, ver: dict) -> str:
    """NCI 里同名概念的定义（name_norm 索引，单条，前 200 字）。"""
    if not ver["ncit"] or not name:
        return ""
    return conn.execute(text("SELECT left(c.definition, 200) FROM atlas_ncit_names n JOIN atlas_ncit_concepts c ON c.version_id = n.version_id AND c.code = n.code "
                             "WHERE n.version_id = :v AND n.name_norm = :n AND c.definition <> '' LIMIT 1"), {"v": ver["ncit"], "n": normalize_name(name)}).scalar() or ""


def card(conn, anchor: str, ver: dict, matched: str | None = None, spelling: str | None = None) -> dict | None:
    """候选卡：正名、别名（≤6，对上的那个放最前并记在 matched_alias）、药的类型、靶点（≤5）、编号、原研公司（有才有）。
    不取底图的“病”（药—病线不等于这个药治什么病）。找不到这个节点，或除名字外什么都没有，返回 None（没依据，不当候选）。"""
    kind, _, ref = anchor.partition(":")
    c = {"name": None, "aliases": [], "matched_alias": None, "type": None, "ids": {}, "targets": [], "definition": "", "definition_source": ""}
    props = {}
    if kind == "skeleton" and ver["skel"]:
        n = conn.execute(text("SELECT name, xrefs, node_type, props FROM atlas_skel_nodes WHERE version_id = :v AND node_id = :i AND kind = 'drug'"), {"v": ver["skel"], "i": ref}).first()
        if not n:
            return None
        c["name"], x = n[0] or ref, n[1] or {}
        c["type"] = n[2] if n[2] and n[2] != "Unknown" else None
        props = n[3] or {}
        c["originator"] = next((str(v) for k, v in (n[3] or {}).items() if k in ("originator", "originator_company") and v), None)
        c["ids"] = {"node": ref, **{k: x[k] for k in ("source_ids", "chemical_abstracts_service_number") if x.get(k)}}
        c["aliases"] = [r[0] for r in conn.execute(text("SELECT alias FROM atlas_skel_aliases WHERE version_id = :v AND node_id = :i ORDER BY alias LIMIT 6"), {"v": ver["skel"], "i": ref})]
        c["targets"] = [r[0] for r in conn.execute(text(
            "SELECT coalesce(g.symbol, g.name) FROM atlas_skel_edges e JOIN atlas_skel_nodes g ON g.version_id = e.version_id AND g.node_id = e.dst_id "
            "WHERE e.version_id = :v AND e.edge_kind = 'drug_gene' AND e.src_id = :i LIMIT 5"), {"v": ver["skel"], "i": ref})]
    elif kind == "ncit" and ver["ncit"]:
        n = conn.execute(text("SELECT name, left(definition, 200), semantic_types FROM atlas_ncit_concepts WHERE version_id = :v AND code = :i"), {"v": ver["ncit"], "i": ref}).first()
        if not n:
            return None
        c["name"], c["definition"], c["ids"] = n[0] or ref, n[1] or "", {"ncit": ref}
        c["type"] = "、".join(str(t) for t in (n[2] or [])[:2]) or None
        c["aliases"] = [r[0] for r in conn.execute(text("SELECT name_norm FROM atlas_ncit_names WHERE version_id = :v AND code = :i ORDER BY name_norm LIMIT 6"), {"v": ver["ncit"], "i": ref})]
    elif kind == "chembl" and ver["chembl"]:
        n = conn.execute(text("SELECT pref_name, molecule_type FROM atlas_chembl_molecules WHERE version_id = :v AND chembl_id = :i"), {"v": ver["chembl"], "i": ref}).first()
        if not n:
            return None
        c["name"], c["ids"], c["type"] = n[0] or ref, {"chembl": ref}, n[1] or None
        c["aliases"] = [r[0] for r in conn.execute(text("SELECT name_norm FROM atlas_chembl_names WHERE version_id = :v AND chembl_id = :i ORDER BY name_norm LIMIT 6"), {"v": ver["chembl"], "i": ref})]
    elif kind == "object":
        n = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id = :i AND kind = 'drug'"), {"i": ref}).first()
        if not n:
            return None
        c["name"], c["ids"] = n[0], {"object": ref}
    else:
        return None
    # 定义：UMLS 定义 → NCI 同名概念 → 底图自己的摘要；都没有就空（前端写“这一项没有资料”）
    if c["definition"]:
        c["definition_source"] = "NCI"
    elif str(props.get("mrdef") or "").strip():
        c["definition"], c["definition_source"] = str(props["mrdef"]).strip()[:200], "UMLS"
    elif c["name"]:
        d = _ncit_definition(conn, c["name"], ver)
        if d:
            c["definition"], c["definition_source"] = d, "NCI"
        elif str(props.get("description") or "").strip():
            c["definition"], c["definition_source"] = str(props["description"]).strip()[:200], "底图摘要"
    if not c["name"] or not (c["ids"] or c["targets"] or c["definition"]):
        return None
    if not matched and spelling:  # 来源没给对上的名字：补找写法里整词出现的别名
        matched = _spelling_alias(conn, kind, ref, ver, _spans(spelling))
    if matched:  # 写法对上的是哪一个名字：放最前，前端标亮；别名只留 6 个时也不丢它
        hit = next((a for a in c["aliases"] if normalize_name(a) == matched), None)
        if hit is None and normalize_name(c["name"]) != matched:
            hit = matched
        c["matched_alias"] = hit
        if hit:
            c["aliases"] = [hit, *[a for a in c["aliases"] if a != hit]][:6]
    if not c.get("originator"):
        c.pop("originator", None)
    return c


def _gate_ok(name: str) -> bool:
    """字典一侧的垃圾名字、不是药的概念，不当候选（认药那一套的名字门）。"""
    from disambiguation import name_gate

    try:
        return not name_gate.garbage_reason(name or "", "library")
    except Exception:  # noqa: BLE001 -- 词表读不到时不拦，由老师把关
        return True


def _basis(source: str, name: str, cd: dict) -> str:
    """显示用的来源：earlier（身份说法里留下的）按实际依据现算，不提“原来连过”；其余原样。"""
    if source != "earlier":
        return source
    if normalize_name(name) == normalize_name(cd["name"]):
        return "exact"
    from disambiguation import name_gate

    st = normalize_name(name_gate.dose_stripped(name) or "")
    if st and (st == normalize_name(cd["name"]) or st in {normalize_name(x) for x in cd.get("aliases") or []}):
        return "dose_stripped"
    return "alias" if cd.get("matched_alias") else "earlier"


def _why(source: str, name: str, matched: str | None, cd: dict) -> str:
    """为什么成了候选，一句话（给人看的）。"""
    m = cd.get("matched_alias") or matched or ""
    return {
        "exact": f"写法和它的名字「{m or cd['name']}」相同",
        "stripped": "去掉盐和剂型后，写法和它的名字相同",
        "earlier": "写法和它的名字或别名相近",
        "dose_stripped": f"去掉剂量后「{m}」和它的名字或别名相同",
        "dev_code": f"写法里的编号「{name}」和它的编号或别名相同",
        "alias": f"写法里有它的别名「{m}」",
    }[source]


def candidates(conn, object_id: str, name: str | None = None) -> list[dict]:
    """一个写法（代表对象）的候选，最多 5 个：{cid, anchor, name, source, source_text, card}。"""
    from core_engine import drug_identity as di
    from core_engine.objects import dev_code
    from disambiguation import name_gate

    _timeout(conn)
    ver = _versions(conn)
    if name is None:
        name = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id = :o"), {"o": object_id}).scalar() or ""
    row = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id = :o AND predicate = 'drug.identity' ORDER BY claim_id DESC LIMIT 1"), {"o": object_id}).first()
    found: dict[str, tuple[int, str, str | None]] = {}  # anchor -> (排序, 来源, 对上的名字)

    def keep(anchor, source, matched=None):
        rank = ORDER.index(source)
        if anchor not in found or rank < found[anchor][0]:
            found[anchor] = (rank, source, matched)

    for h in _from_identity((row[0] if row else None) or {}):
        keep(h["anchor"], "stripped" if h["via"] == "stripped" else "earlier")
    own = normalize_name(name)
    for h in lookup_names(conn, [own], ver):
        keep(h["anchor"], "exact" if h["via"] == "name" else "alias", h["norm"])
    stripped = name_gate.dose_stripped(name)
    if stripped:
        for h in lookup_names(conn, [normalize_name(stripped)], ver):
            keep(h["anchor"], "dose_stripped" if h["via"] == "name" else "alias", h["norm"])
    if di.code_like(name) or dev_code(name):
        code = dev_code(name) or "".join(ch for ch in name.upper() if ch.isalnum())
        for h in lookup_compact(conn, code.lower(), ver) + lookup_compact(conn, code, ver):
            keep(h["anchor"], "dev_code")
    out, seen = [], set()
    kind_rank = {"skeleton": 0, "object": 1, "chembl": 2, "ncit": 3}  # 同一个名字在几个库里都有：底图节点优先，别的不重复列
    for anchor, (rank, source, matched) in sorted(found.items(), key=lambda kv: (kv[1][0], kind_rank.get(kv[0].partition(":")[0], 9), kv[0])):
        if anchor == f"object:{object_id}":
            continue
        cd = card(conn, anchor, ver, matched, name)
        if not cd or not _gate_ok(cd["name"]) or normalize_name(cd["name"]) in seen:
            continue
        seen.add(normalize_name(cd["name"]))
        shown = _basis(source, name, cd)  # 内部 source 不变（别处按它判理由），显示的文字按依据走
        out.append({"anchor": anchor, "name": cd["name"], "source": source, "source_text": SOURCE_TEXT[shown], "why": _why(shown, name, matched, cd), "card": cd})
        if len(out) >= MAX_CANDIDATES:
            break
    for i, c in enumerate(out, 1):
        c["cid"] = f"c{i}"
    return out


def view(conn, object_id: str, *, force: bool = False) -> dict:
    """{object_id, name, candidates, spelling_side, ok}：ok＝写法一边有看得见的出处，并且至少 1 个候选有卡。进程内缓存。"""
    if not force and object_id in _CACHE:
        return _CACHE[object_id]
    if len(_CACHE) > 5000:
        _CACHE.clear()
    side = ev.sides_for(conn, object_id)[0]
    name = side.get("name") or ""
    cands = candidates(conn, object_id, name)
    got = {"object_id": object_id, "name": name, "candidates": cands, "spelling_side": side, "ok": ev.visible(side) and bool(cands)}
    _CACHE[object_id] = got
    return got


def find(conn, object_id: str, anchor: str) -> dict | None:
    return next((c for c in view(conn, object_id)["candidates"] if c["anchor"] == anchor), None)


def reasons_allowed(name: str, cand: dict) -> dict:
    """理由里程序能算出不成立的置灰：只差大小写空格连字符、只差剂型或盐、同一编号。"""
    from core_engine.submissions import squash

    cn = cand["name"] or ""
    same_squash = squash(name) == squash(cn)
    ids = {str(v).lower() for v in (cand.get("card") or {}).get("ids", {}).values() if isinstance(v, str)}
    ids |= {str(x).lower() for v in (cand.get("card") or {}).get("ids", {}).values() if isinstance(v, list) for x in v}
    has_id = any(tok.lower() in ids for tok in name.replace("/", " ").split())
    return {"case_space_hyphen": same_squash, "salt_form": cand["source"] in ("exact", "stripped", "earlier", "dose_stripped") and not same_squash,
            "same_id": has_id}


def main(argv=None) -> int:
    from core_engine import judgments
    from db.session import get_engine

    p = argparse.ArgumentParser()
    p.add_argument("--tier", type=int, default=0)
    p.add_argument("--report", action="store_true", help="只读：报这一档能出候选的有几个")
    p.add_argument("--examples", type=int, default=20)
    a = p.parse_args(argv)
    eng = get_engine()
    rows = [r for r in judgments.pending(kind="drug_link", limit=100000, engine=eng)["rows"] if r.get("tier") == a.tier]
    stat = {"total": len(rows), "with_candidate": 0, "visible_spelling": 0, "sendable": 0}
    by_source: dict[str, int] = {}
    ex = []
    with eng.connect() as conn:
        for r in rows:
            v = view(conn, r["object"]["id"])
            c = v["candidates"]
            stat["with_candidate"] += bool(c)
            stat["visible_spelling"] += ev.visible(v["spelling_side"])
            stat["sendable"] += v["ok"]
            for x in c:
                by_source[x["source"]] = by_source.get(x["source"], 0) + 1
            if len(ex) < a.examples:
                ex.append({"name": r["object"]["name"], "candidates": [(x["name"], x["source_text"]) for x in c]})
    print(json.dumps({"tier": a.tier, **stat, "candidates_by_source": by_source, "examples": ex}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
