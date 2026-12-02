"""
药名消歧（M52）：把登记库试验组药的名字认到骨架里的药、我们已有的药，或新建骨架外的药；结果记成药对象上的 drug.identity 说法。
流程在 disambiguation/drug_flow.py；这里管读库、造查找表、写说法、汇总、复核、换骨架版本后重对。

  python -m core_engine.drug_identity alias-index                       从 trial.drug_aliases 说法重建药别名查找表
  python -m core_engine.drug_identity resolve [--from atlas|census] [--ncts 文件] [--dry-run] [--limit N] [--objects 对象…] [--skeleton-version N]
  python -m core_engine.drug_identity explain 名字 [--aliases a,b] [--mesh D…,D…] [--text 原文] [--tumor yes|no]
  python -m core_engine.drug_identity review-list | review --drug … --anchor … --evidence … --by …
  python -m core_engine.drug_identity relink --old N --new N
经 scripts/atlas.sh run 跑（临时库见交付说明）。最后一行是 JSON，带 db（当前库名）。
"""
import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from loguru import logger
from sqlalchemy import text

from core_engine.objects import _latest, append_claim, clean_generic_name, find_dev_codes, load_drug_words, normalize_name, object_id
from disambiguation.drug_flow import DrugIndex, code_of, resolve_one, tumor_of

CONFIG_FILE = Path(__file__).resolve().parents[1] / "ontology" / "drug_identity.json"
TOP_PAIRS = 20  # 骨架里并掉的两个 ChEMBL 节点（只差 anhydrous、hydrate、盐的后缀），按药名列前 20 对
TOP_UNMATCHED = 50  # 关掉向量的代价：不是代号样式、又没认上的名字，按名下试验数列前 50


def load_config(path: Path = CONFIG_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ── 读：查找表 ────────────────────────────────────────────────────────
def _add(d: dict, key: str, val) -> None:
    if key:
        d.setdefault(key, set()).add(val)


def skeleton_version(conn, version_id: int | None = None) -> dict | None:
    """用哪一版骨架：指定的，否则 active；没有 active 取最近一份（临时库里还没切换时用）。"""
    q = ("SELECT version_id, name, version FROM atlas_skeleton_versions WHERE " +
         ("version_id=:v" if version_id else "status='active'"))
    row = conn.execute(text(q), {"v": version_id}).mappings().first()
    if not row and not version_id:
        row = conn.execute(text("SELECT version_id, name, version FROM atlas_skeleton_versions ORDER BY version_id DESC LIMIT 1")).mappings().first()
    return dict(row) if row else None


def pubdb_version(conn, source: str) -> int | None:
    return conn.execute(text("SELECT version_id FROM atlas_pubdb_versions WHERE source=:s AND status='active'"), {"s": source}).scalar()


def load_index(conn, version_id: int | None = None) -> DrugIndex:
    """把骨架药别名、NCI 名字、ChEMBL 名字、药别名表、旧字典里没核实的药名一次读进内存。没有的库（没下载）就是空的。"""
    idx = DrugIndex()
    words = load_drug_words()
    sv = skeleton_version(conn, version_id)
    if sv:
        idx.skeleton = {"name": sv["name"], "version": sv["version"], "version_id": sv["version_id"]}
        v = sv["version_id"]
        for r in conn.execute(text("SELECT node_id, node_type, name, xrefs FROM atlas_skel_nodes WHERE version_id=:v AND kind='drug'"), {"v": v}):
            idx.skel_type[r.node_id] = r.node_type
            idx.skel_name[r.node_id] = r.name
            idx.skel_ids[r.node_id.upper()] = r.node_id
            if ":" in r.node_id:
                idx.skel_ids[r.node_id.split(":", 1)[1].upper()] = r.node_id
        for r in conn.execute(text("SELECT node_id, xrefs FROM atlas_skel_nodes WHERE version_id=:v AND kind='drug' AND xrefs ? 'source_ids'"), {"v": v}):
            for x in r.xrefs.get("source_ids") or []:
                idx.skel_ids.setdefault(str(x).upper(), r.node_id)  # 自己的编号优先
        for r in conn.execute(text("SELECT a.alias, a.alias_norm, a.node_id FROM atlas_skel_aliases a JOIN atlas_skel_nodes n "
                                   "ON n.version_id=a.version_id AND n.node_id=a.node_id WHERE a.version_id=:v AND n.kind='drug'"), {"v": v}):
            _add(idx.skel_names, r.alias_norm, r.node_id)
            _add(idx.skel_compact, code_of(r.alias, words, lenient=True), r.node_id)
        for r in conn.execute(text("SELECT chembl_node_id, drugbank_node_id FROM atlas_skel_same_drug WHERE version_id=:v AND status='paired'"), {"v": v}):
            both = [r.chembl_node_id, r.drugbank_node_id]
            idx.pairs[r.chembl_node_id] = idx.pairs[r.drugbank_node_id] = (r.chembl_node_id, both)
    nv = pubdb_version(conn, "ncit")
    if nv:
        for r in conn.execute(text("SELECT name_norm, name_compact, code FROM atlas_ncit_names WHERE version_id=:v"), {"v": nv}):
            _add(idx.ncit_names, r.name_norm, r.code)
            _add(idx.ncit_compact, r.name_compact, r.code)
        for r in conn.execute(text("SELECT code, name, left(definition, 600) AS definition, parent_names, semantic_types FROM atlas_ncit_concepts WHERE version_id=:v"), {"v": nv}):
            idx.ncit_info[r.code.upper()] = {"name": r.name, "definition": r.definition, "parents": r.parent_names, "semantic": r.semantic_types}
    cv = pubdb_version(conn, "chembl")
    if cv:
        for r in conn.execute(text("SELECT name_norm, name_compact, chembl_id FROM atlas_chembl_names WHERE version_id=:v"), {"v": cv}):
            _add(idx.chembl_names, r.name_norm, r.chembl_id)
            _add(idx.chembl_compact, r.name_compact, r.chembl_id)
        for r in conn.execute(text("SELECT chembl_id, pref_name, molecule_type FROM atlas_chembl_molecules WHERE version_id=:v"), {"v": cv}):
            idx.chembl_info[r.chembl_id.upper()] = {"name": r.pref_name, "type": r.molecule_type}
    for r in conn.execute(text("SELECT object_id, alias_norm, alias_compact, kind FROM atlas_drug_alias_index")):
        idx.own.setdefault(r.alias_norm, []).append((r.object_id, r.kind))
        if r.alias_compact:
            idx.own_compact.setdefault(r.alias_compact, []).append((r.object_id, r.kind))
    try:  # 旧字典：只读没核实的 Drug，当候选提示；已核实的是 PrimeKG，已由骨架取代，不读
        rows = conn.execute(text("SELECT d.id, a.name FROM entity_aliases a JOIN entity_dict d ON d.id=a.dict_id WHERE d.entity_type='Drug' "
                                 "AND NOT d.is_verified AND NOT d.is_deleted AND NOT a.is_deleted")).all()
        for r in rows:
            idx.legacy.setdefault(normalize_name(r.name), []).append({"dict_id": r.id, "name": r.name})
    except Exception:  # 没有旧字典表（临时库）
        conn.rollback()
    return idx


def build_alias_index(engine) -> dict:
    """trial.drug_aliases 说法（每个试验最新一条）→ atlas_drug_alias_index。整张重建（派生表）。"""
    words = load_drug_words()
    rows = []
    with engine.begin() as conn:
        for c in conn.execute(text("SELECT DISTINCT ON (subject_id) claim_id, value FROM atlas_claims WHERE predicate='trial.drug_aliases' "
                                   "ORDER BY subject_id, claim_id DESC")):
            for it in (c.value or {}).get("items", []):
                for kind, name in [("name", it.get("name"))] + [("alias", a) for a in it.get("other_names") or []]:
                    n = normalize_name(name or "")
                    if n:
                        rows.append({"o": it["drug"], "n": n, "c": code_of(name, words, lenient=True) or None, "k": kind, "id": c.claim_id})
        conn.execute(text("DELETE FROM atlas_drug_alias_index"))
        if rows:
            conn.execute(text("INSERT INTO atlas_drug_alias_index (object_id, alias_norm, alias_compact, kind, claim_id) "
                              "VALUES (:o, :n, :c, :k, :id) ON CONFLICT DO NOTHING"), rows)
    return {"alias_rows": len(rows)}


# ── 读：要认的药 ──────────────────────────────────────────────────────
def _tumor_ctx(mesh_ids, ancestors, cond_text, cfg):
    return tumor_of(mesh_ids, ancestors, cond_text, cfg)


def drugs_from_atlas(conn, cfg: dict, limit: int | None = None, objects: list[str] | None = None) -> tuple[list[dict], dict]:
    """Atlas 里有 trial.test_drugs 说法的药对象。返回 (药列表, {药对象: [登记号]})。ctx：别名栏、试验是不是肿瘤、原名文字。"""
    trials_of, names_of = defaultdict(set), defaultdict(set)
    for c in conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate='trial.test_drugs' "
                               "ORDER BY subject_id, claim_id DESC")):
        for d in (c.value or {}).get("drugs", []):
            trials_of[d["object_id"]].add(c.subject_id)
            names_of[d["object_id"]].add(d.get("name") or "")
    alias_of = defaultdict(set)
    for c in conn.execute(text("SELECT DISTINCT ON (subject_id) value FROM atlas_claims WHERE predicate='trial.drug_aliases' ORDER BY subject_id, claim_id DESC")):
        for it in (c.value or {}).get("items", []):
            alias_of[it["drug"]].update(it.get("other_names") or [])
    cond = {}
    for c in conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value, quote FROM atlas_claims WHERE predicate='trial.conditions' ORDER BY subject_id, claim_id DESC")):
        cond[c.subject_id] = ([x["object_id"].rsplit(":", 1)[-1] for x in c.value or [] if x.get("object_id")], c.quote or "")  # 没对上词表的没有 object_id
    anc = {}
    ncts = sorted(t.rsplit(":", 1)[-1] for ts in trials_of.values() for t in ts)
    for i in range(0, len(ncts), 1000):
        for r in conn.execute(text("SELECT nct, mesh_ancestors FROM atlas_census_members WHERE pull_id=(SELECT max(pull_id) FROM atlas_census_pulls WHERE ok) "
                                   "AND nct = ANY(:n)"), {"n": ncts[i:i + 1000]}):
            anc["trial:nct:" + r.nct] = r.mesh_ancestors or []
    objs = {r.object_id: dict(r._mapping) for r in conn.execute(text("SELECT object_id, id_scheme, id_value, name FROM atlas_objects WHERE kind='drug'"))}
    out = []
    pick = set(objects) if objects else None
    for oid in sorted(o for o in trials_of if pick is None or o in pick)[: limit or None]:
        if oid not in objs:
            continue
        per = [_tumor_ctx(cond.get(t, ([], ""))[0], anc.get(t, []), cond.get(t, ([], ""))[1], cfg) for t in trials_of[oid]]
        tumor = True if any(p is True for p in per) else (False if per and all(p is False for p in per) else None)
        names = sorted(n for n in names_of[oid] if n)
        out.append({**objs[oid], "ctx": {"aliases": sorted(alias_of[oid]), "tumor": tumor, "text": " ".join(names + sorted(alias_of[oid]))}})
    return out, {k: sorted(v) for k, v in trials_of.items()}


def drugs_from_census(conn, ncts: list[str], cfg: dict) -> tuple[list[dict], dict]:
    """普查盘成员的 arm_drugs（过 M10 的拆洗函数）。没有别名栏。只读，调用方强制 dry-run。"""
    words = load_drug_words()
    objs, trials_of, per_tumor = {}, defaultdict(set), defaultdict(list)
    for r in conn.execute(text("SELECT nct, arm_drugs, mesh_ids, mesh_ancestors, conditions FROM atlas_census_members WHERE "
                               "pull_id=(SELECT max(pull_id) FROM atlas_census_pulls WHERE ok) AND nct = ANY(:n)"), {"n": ncts}):
        tumor = _tumor_ctx(r.mesh_ids or [], r.mesh_ancestors or [], " ".join(r.conditions or []), cfg)
        for name in r.arm_drugs or []:
            if "placebo" in name.lower():
                continue
            codes = find_dev_codes(name, words) or ([(code_of(name, words), name)] if code_of(name, words) else [])
            if codes:
                found = [(object_id("drug", "dev_code", c), "dev_code", c, frag) for c, frag in codes]
            else:
                g = clean_generic_name(name, words)
                found = [(object_id("drug", "name", g), "name", g, name)] if g else []
            for oid, scheme, value, nm in found:
                objs.setdefault(oid, {"object_id": oid, "id_scheme": scheme, "id_value": value, "name": nm})
                trials_of[oid].add(r.nct)
                per_tumor[oid].append(tumor)
    out = []
    for oid, o in sorted(objs.items()):
        per = per_tumor[oid]
        tumor = True if any(p is True for p in per) else (False if per and all(p is False for p in per) else None)
        out.append({**o, "ctx": {"aliases": [], "tumor": tumor, "text": o["name"]}})
    return out, {k: sorted(v) for k, v in trials_of.items()}


# ── 认 ────────────────────────────────────────────────────────────────
def resolve_many(drugs: list[dict], idx: DrugIndex, cfg: dict) -> dict[str, dict]:
    words = load_drug_words()
    # 别名栏并排写的名字只出候选（12-02），不再"跟着另一个药对象的结果走"
    return {d["object_id"]: resolve_one(d, d["ctx"], idx, cfg, words) for d in drugs}


def summarize(res: dict[str, dict], drugs: list[dict], trials_of: dict, idx: DrugIndex) -> dict:
    words = load_drug_words()
    kinds = Counter()
    by_step = Counter()
    for r in res.values():
        i = r["identity"]
        if i["status"] == "matched":
            t = i["anchor"]["type"]
            kinds["skeleton" if t == "skeleton" else "existing" if t == "object" else "public_other"] += 1
        else:
            kinds[i["status"]] += 1
        by_step[i["step"]] += 1
    skel_trials = {t for oid, r in res.items() if r["identity"]["anchor"].get("type") == "skeleton" for t in trials_of.get(oid, [])}
    name_of = {d["object_id"]: d["name"] for d in drugs}
    unmatched = sorted(((len(trials_of.get(oid, [])), name_of[oid]) for oid, r in res.items()
                        if r["identity"]["status"] in ("new", "human") and r["identity"]["anchor"].get("type") != "object"
                        and not code_of(name_of[oid], words)), reverse=True)[:TOP_UNMATCHED]
    merged = {}
    for oid, r in res.items():
        m = r["identity"].get("merge_candidate")
        if m:
            e = merged.setdefault(m["main"], {"rule": m["rule"], "nodes": m["names"], "drugs": set(), "trials": set()})
            e["drugs"].add(name_of[oid])
            e["trials"].update(trials_of.get(oid, []))
    pairs = sorted(({"rule": e["rule"], "nodes": e["nodes"], "drug_names": sorted(e["drugs"])[:3], "trials": len(e["trials"])} for e in merged.values()),
                   key=lambda x: (x["rule"] != "hydrate_or_salt", -x["trials"], x["drug_names"][0].lower()))
    via = Counter(r["identity"].get("via") or "?" for r in res.values() if r["identity"]["status"] == "matched")
    pair_cands = {tuple(sorted((oid, p))) for oid, r in res.items() for p in r["identity"].get("paired_with", [])}
    return {"auto_linked": {"hard_id_public": via["public_id"], "dev_code_candidates": via["code"], "exact": via["alias"], "stripped": via["alias_stripped"]},
            "by_subclass": dict(Counter(r["identity"].get("subclass") for r in res.values() if r["identity"]["status"] == "matched" and r["identity"].get("subclass"))),
            "candidates": {"skeleton_merge": len(merged), "alias_pair": len(pair_cands)},
            "to_review_list": {"human": kinds["human"], "rejected_by_check": kinds["rejected_by_check"],
                               "skeleton_merge_candidate": sum(1 for r in res.values() if r["identity"].get("merge_candidate"))},
            "merge_candidates": {"rxnorm_ingredient": sum(1 for e in merged.values() if e["rule"] == "rxnorm_ingredient"),
                                 "hydrate_or_salt": sum(1 for e in merged.values() if e["rule"] == "hydrate_or_salt")},
            "merge_candidates_hydrate_or_salt_top20": [x for x in pairs if x["rule"] == "hydrate_or_salt"][:TOP_PAIRS],
            "names_total": len(res), "skeleton": kinds["skeleton"], "public_other": kinds["public_other"], "existing": kinds["existing"],
            "new": kinds["new"], "human": kinds["human"], "rejected_by_check": kinds["rejected_by_check"], "by_step": dict(by_step),
            "trials_with_skeleton_drug": len(skel_trials), "skeleton_version": idx.skeleton.get("version"),
            "non_code_unmatched": len([1 for oid, r in res.items() if r["identity"]["status"] in ("new", "human")
                                       and r["identity"]["anchor"].get("type") != "object" and not code_of(name_of[oid], words)]),
            "non_code_unmatched_top": [{"name": n, "trials": c} for c, n in unmatched],
            "human_list": [{"name": name_of[oid], "why": r["identity"]["reason"], "candidates": [c.get("ref") for c in r["identity"]["candidates"]][:6]}
                           for oid, r in res.items() if r["identity"]["status"] == "human"][:TOP_UNMATCHED]}


LAYER_OF_VIA = {"public_id": "hard_id", "code": "hard_id", "alias": "exact", "alias_stripped": "stripped"}


def _pending_spot(i: dict) -> dict:
    """这个小类的抽检还没过（或没记过、或三次不过归人核）：只出候选（转人工，step=pending_spot_check），带小类，原来对上的当候选。"""
    return {**i, "status": "human", "anchor": {"type": "human"}, "step": "pending_spot_check", "candidate_of": i.get("anchor"),
            "reason": "这一层自动连要抽检过了才许连，抽检还没过，先出候选", "candidates": [*i.get("candidates", []), {
                "kind": (i.get("anchor") or {}).get("type", ""), "ref": i.get("matched_name", ""), "name": i.get("matched_name", ""), "why_not_auto": "spot_check_pending"}][:10]}


# ── 新来的同写法自动连（M69 第二段）──────────────────────────────────────
def confirmed_spellings(conn) -> dict:
    """人确认过的写法 {spelling_key: {anchor, status, judgment_id, rep, value} 或 "conflict"}。
    只认最新一条 drug.identity 是 reviewed、step=review/review_follow、对应判断是 link_drug 且没被撤销的；同写法两个不同锚点记 "conflict"（不连）。纯中文名 key 为空，不收。"""
    from core_engine.judgments import KIND_LINK_DRUG, spelling_key

    rows = conn.execute(text(
        "SELECT c.subject_id, o.name, c.value FROM atlas_claims c JOIN atlas_objects o ON o.object_id = c.subject_id "
        "JOIN atlas_claims j ON j.predicate = 'human.judgment' AND j.claim_id = CASE WHEN c.value->>'judgment_id' ~ '^[0-9]+$' THEN (c.value->>'judgment_id')::bigint END "
        "WHERE c.predicate = 'drug.identity' AND c.method = 'reviewed' AND c.value->>'step' IN ('review', 'review_follow') AND j.value->>'kind' = :k "
        "AND NOT EXISTS (SELECT 1 FROM atlas_claims n WHERE n.subject_id = c.subject_id AND n.predicate = 'drug.identity' AND n.claim_id > c.claim_id) "
        "AND NOT EXISTS (SELECT 1 FROM atlas_claims r WHERE r.predicate = 'human.judgment' AND r.value->>'revokes' = c.value->>'judgment_id')"),
        {"k": KIND_LINK_DRUG}).all()
    out: dict = {}
    for oid, name, v in rows:
        key = spelling_key(name)
        if len(key) < 3:
            continue
        hit = {"anchor": v.get("anchor"), "status": v.get("status"), "judgment_id": v.get("judgment_id"), "rep": v.get("follows") or oid, "value": v}
        have = out.get(key)
        if have is None:
            out[key] = hit
        elif have != "conflict" and have["anchor"] != hit["anchor"]:
            out[key] = "conflict"
        elif have != "conflict" and v.get("step") == "review":
            out[key] = hit  # 代表用判断本人那一条
    return out


def confirmed_spelling(conn, key: str):
    """单个写法 key 的人工确认（没有返回 None，冲突返回 "conflict"）。批量写时用 confirmed_spellings 取一次。"""
    return confirmed_spellings(conn).get(key)


def inherit(conf: dict, oid: str, name: str, auto_value: dict, auto_method: str) -> tuple[dict, str] | None:
    """同写法有人工确认就用人工的（step=review_inherit），程序自己的结果留在 auto；没有、冲突、自己就是代表返回 None。"""
    from core_engine.judgments import spelling_key

    key = spelling_key(name)
    hit = conf.get(key) if len(key) >= 3 else None
    if not hit or hit == "conflict" or hit["rep"] == oid:
        return None
    value = {**hit["value"], "step": "review_inherit", "follows": hit["rep"], "judgment_id": hit["judgment_id"], "at": _now(),
             "reason": f"凭人工确认（判断 {hit['judgment_id']}）：同写法自动连", "auto": auto_value, "auto_method": auto_method}
    value.pop("restored_by", None)
    return value, "reviewed"


def revert_inherited(conn, judgment_id: int, revoke_id: int) -> list[str]:
    """撤销那次人工确认时：自动连上来的对象（最新一条是 review_inherit 且凭的就是这条判断）回到程序自己的结果。后来被别的判断盖过的不动。"""
    out = []
    for oid, v in conn.execute(text(
            "SELECT c.subject_id, c.value FROM atlas_claims c WHERE c.predicate = 'drug.identity' AND c.value->>'step' = 'review_inherit' "
            "AND c.value->>'judgment_id' = :j AND NOT EXISTS (SELECT 1 FROM atlas_claims n WHERE n.subject_id = c.subject_id "
            "AND n.predicate = 'drug.identity' AND n.claim_id > c.claim_id)"), {"j": str(judgment_id)}).all():
        auto = v.get("auto")
        if auto:
            append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "value": {**auto, "restored_by": revoke_id},
                                "method": v.get("auto_method") or "registry", "version_id": None, "quote": "人工确认已撤销，回到程序结果"})
            out.append(oid)
    return out


def write_identity(engine, res: dict[str, dict], passed: set[str] | None = None) -> int:
    """passed：可以自动连的小类（见 eligible_subclasses：AI 抽检通过待老师复看、或老师复看通过的）。给了就按它办：自动连的小类不在里面的写成候选。不给（None）不拦。"""
    added = 0
    with engine.begin() as conn:
        conf = confirmed_spellings(conn)
        names = {r.object_id: r.name for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": list(res)})}
        for oid, r in res.items():
            last = _latest(conn, oid, "drug.identity") or {}
            if last.get("method") == "reviewed" or (last.get("value") or {}).get("step") in ("merge_rule", "extraction_fix"):
                continue  # 人工复核过的、按规则并过的（drug_recheck merge-rule）不被自动结果盖掉
            i = r["identity"]
            if passed is not None and i.get("status") == "matched" and i.get("subclass") and i["subclass"] not in passed:
                i = _pending_spot(i)
            if passed is not None and i.get("status") == "matched" and i.get("subclass") in passed:
                i = {**i, **_audit_fields(i["subclass"])}
            got = inherit(conf, oid, names.get(oid, ""), i, r["method"])
            if got:
                added += append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "value": got[0], "method": got[1], "version_id": None,
                                             "quote": got[0]["reason"][:300]})
                continue  # 人工为准：不再出程序算的并排候选
            added += append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "value": i, "method": r["method"],
                                         "version_id": None, "quote": (i.get("matched_name") or i["reason"])[:300]})
            for other in i.get("paired_with", []):
                added += _candidate_pair(conn, oid, other, "登记库别名栏里并排写的名字（写法相近，只出候选）")
    return added


def _candidate_pair(conn, a: str, b: str, evidence: str) -> int:
    """两个药对象可能是同一个：记 drug.possibly_same（待人核），进 M60 等人核清单。这一对已经有过任何一条说法（人判过或已在清单里）就不再写。"""
    for x, y in ((a, b), (b, a)):
        prev = _latest(conn, x, "drug.possibly_same")
        if prev and (prev["value"] or {}).get("object_id") == y:
            return 0
    return int(append_claim(conn, {"subject_id": a, "predicate": "drug.possibly_same", "method": "registry", "version_id": None, "quote": evidence[:300],
                                   "value": {"object_id": b, "status": "待人核", "evidence": evidence}}))


# ── 复核、清单、换版本 ────────────────────────────────────────────────
def latest_identities(conn, limit: int = 100000) -> list[dict]:
    return [dict(r._mapping) for r in conn.execute(text(
        "SELECT DISTINCT ON (subject_id) subject_id, value, method, claim_id FROM atlas_claims WHERE predicate='drug.identity' "
        "ORDER BY subject_id, claim_id DESC LIMIT :l"), {"l": limit})]


def review_list(engine) -> dict:
    with engine.connect() as conn:
        rows = [{"drug": r["subject_id"], "status": r["value"]["status"], "reason": r["value"]["reason"], "candidates": r["value"]["candidates"]}
                for r in latest_identities(conn) if r["value"]["status"] in ("human", "rejected_by_check")]
    return {"count": len(rows), "rows": rows}


def parse_anchor(spec: str, idx: DrugIndex | None = None) -> dict:
    kind, _, ref = spec.partition(":")
    if kind == "new" and not ref:
        return {"type": "new"}
    if kind in ("ncit", "chembl", "object") and ref:
        return {"type": kind, {"ncit": "code", "chembl": "chembl_id", "object": "object_id"}[kind]: ref}
    if kind == "skeleton" and ref:
        scheme = ref.split(":", 1)[0].lower() if ":" in ref else "chembl"
        return {"type": "skeleton", "skeleton": "optimuskg", "node_ids": [ref], "id_scheme": scheme, "id_value": ref.split(":", 1)[-1]}
    raise ValueError(f"看不懂的锚点：{spec}（写 skeleton:节点编号 / ncit:编号 / chembl:编号 / object:对象编号 / new）")


def review(engine, drug: str, anchor: str, evidence: str, by: str) -> dict:
    if not evidence.strip() or not by.strip():
        return {"ok": False, "error": "没有出处不写：--evidence 和 --by 都要"}
    value = {"anchor": parse_anchor(anchor), "status": "matched" if anchor != "new" else "new", "step": "review", "reason": f"人工复核（{by}）：{evidence}",
             "matched_name": "", "candidates": [], "checks": {"tumor_class": "na", "form": "na"}}
    with engine.begin() as conn:
        if not conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id=:o AND kind='drug'"), {"o": drug}).first():
            return {"ok": False, "error": "没有这个药对象"}
        added = append_claim(conn, {"subject_id": drug, "predicate": "drug.identity", "value": value, "method": "reviewed", "version_id": None, "quote": evidence[:300]})
    return {"ok": True, "added": int(added)}


def relink(engine, old: int, new: int) -> dict:
    """换骨架版本后：anchor 是骨架节点的说法，按 id_scheme、id_value 到新版本里重找；找到的追加新说法，找不到的列清单。"""
    found, lost = 0, []
    with engine.begin() as conn:
        nodes = {r.node_id for r in conn.execute(text("SELECT node_id FROM atlas_skel_nodes WHERE version_id=:v AND kind='drug'"), {"v": new})}
        meta = dict(conn.execute(text("SELECT name, version FROM atlas_skeleton_versions WHERE version_id=:v"), {"v": new}).first()._mapping)
        partners = {}
        for r in conn.execute(text("SELECT chembl_node_id c, drugbank_node_id d FROM atlas_skel_same_drug WHERE version_id=:v AND status='paired'"), {"v": new}):
            partners[r.c], partners[r.d] = [r.c, r.d], [r.c, r.d]
        for r in latest_identities(conn):
            a = r["value"].get("anchor") or {}
            if a.get("type") != "skeleton":
                continue
            node = a["id_value"] if a["id_scheme"] == "chembl" else f"{a['id_scheme'].upper()}:{a['id_value']}"
            if node not in nodes:
                lost.append({"drug": r["subject_id"], "node": node})
                continue
            value = {**r["value"], "anchor": {**a, "version": meta["version"], "node_ids": partners.get(node, [node])}}
            found += append_claim(conn, {"subject_id": r["subject_id"], "predicate": "drug.identity", "value": value, "method": r["method"],
                                         "version_id": None, "quote": r.get("quote") or ""})
    return {"relinked": found, "not_found": len(lost), "not_found_list": lost[:200]}


# ── 抽检（M68）：自动连的每条规则每次抽 200 条给人看，连错不超过 1 条才算过 ─────────────────
SPOT_N = 200


def spot_check(engine, n: int = SPOT_N, out: Path | None = None, seed: int = 20261202) -> dict:
    """自动连上的认药结果，分层随机抽样（固定种子）：hard_id（编号相同：公开库编号、规范化后的研发代号）、exact（整名全等）、
    stripped（去剂型词和成盐写法后全等）、merge_rule（老路子药去剂型剂量后同名并）。每层最多抽 n 条，写成 CSV；通过标准：每层连错不超过 1 条。"""
    import csv
    import random

    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '120s'"))
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT DISTINCT ON (c.subject_id) c.subject_id AS object_id, o.name, c.method, c.value FROM atlas_claims c "
            "JOIN atlas_objects o ON o.object_id = c.subject_id WHERE c.predicate = 'drug.identity' ORDER BY c.subject_id, c.claim_id DESC LIMIT 200000"))]
    layers: dict[str, list] = {"hard_id": [], "exact": [], "stripped": [], "merge_rule": []}
    for r in rows:
        v = r["value"] or {}
        if v.get("status") != "matched" or r["method"] == "reviewed":
            continue
        if v.get("step") == "merge_rule":
            layers["merge_rule"].append(r)
        elif v.get("via") in ("public_id", "code"):
            layers["hard_id"].append(r)
        elif v.get("via") == "alias":
            layers["exact"].append(r)
        elif v.get("via") == "alias_stripped":
            layers["stripped"].append(r)
    rng, picked = random.Random(seed), []
    for name, items in layers.items():
        for r in sorted(rng.sample(items, min(n, len(items))), key=lambda x: x["object_id"]):
            a = r["value"].get("anchor") or {}
            picked.append({"layer": name, "object_id": r["object_id"], "name": r["name"], "matched_name": r["value"].get("matched_name", ""),
                           "anchor": a.get("object_id") or a.get("code") or a.get("chembl_id") or ",".join(a.get("node_ids", [])[:2]),
                           "reason": r["value"].get("reason", ""), "correct(是/否)": ""})
    if out:
        with Path(out).open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(picked[0]) if picked else ["layer"])
            w.writeheader()
            w.writerows(picked)
    return {"layers": {k: {"total": len(v), "sampled": min(n, len(v))} for k, v in layers.items()}, "pass_rule": "每层连错不超过 1 条",
            "out": str(out) if out else None}


# ── 名字门：撤回已写的不合格自动连，和不写库的模拟抽检（M68，12-02）────────────
def _now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_all(engine, cfg: dict):
    with engine.connect() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        idx = load_index(conn)
        drugs, trials_of = drugs_from_atlas(conn, cfg)
        old = {r["subject_id"]: r for r in latest_identities(conn, 1000000)}
    return idx, drugs, trials_of, resolve_many(drugs, idx, cfg), old


def random_batch(items: list, sample: int | None, seed: int) -> list:
    """先一小批必须随机（产品 12-02）：按固定种子随机取 sample 个，不取前 N 个。sample 空＝全部。"""
    import random

    items = sorted(items, key=lambda x: x[0])
    return items if not sample else sorted(random.Random(seed).sample(items, min(sample, len(items))), key=lambda x: x[0])


def revoke_gate(engine, cfg: dict, by: str, apply: bool = False, sample: int | None = None, seed: int = 20261202) -> dict:
    """整名全等、去盐后全等两级里，过不了名字门的已写连接撤成候选：追加一条 drug.identity（转人工，step=gate，带原来对上的当候选），
    记谁（by）、哪天（at）、哪条规则（rule＝门的版本）、撤的是哪条（revoked_claim_id）。原来那条不改不删。硬编号和人工复核过的不碰。
    不带 --apply 只预演。"""
    from disambiguation import name_gate

    if apply and not by.strip():
        raise ValueError("--apply 要带 --by（谁执行的）")
    idx, drugs, trials_of, res, old = _resolve_all(engine, cfg)
    version = name_gate.load_gate()["version"]
    todo, at = [], _now()
    for oid, r in res.items():
        i, o = r["identity"], old.get(oid)
        if i.get("step") != "gate" or not o:
            continue
        ov = o["value"] or {}
        if ov.get("status") != "matched" or o["method"] == "reviewed" or ov.get("step") in ("merge_rule", "extraction_fix", "review", "unmerge"):
            continue
        if ov.get("via") not in ("alias", "alias_stripped"):
            continue
        value = {**i, "by": by.strip(), "at": at, "rule": f"drug_name_gate {version}", "revoked_claim_id": o["claim_id"],
                 "revoked_from": {"anchor": ov.get("anchor"), "matched_name": ov.get("matched_name"), "via": ov.get("via")}}
        todo.append((oid, value, ov["via"], i["gate"]["side"], i["gate"]["reason"]))
    total_todo = len(todo)
    todo = random_batch(todo, sample, seed)
    added = 0
    if apply and todo:
        with engine.begin() as conn:
            for oid, value, *_ in todo:
                added += append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "value": value, "method": "registry", "version_id": None,
                                             "quote": value["reason"][:300]})
    names = {d["object_id"]: d["name"] for d in drugs}
    return {"revoke": len(todo), "revoke_total_if_all": total_todo, "sample": sample, "seed": seed, "by_layer": {"exact": sum(1 for t in todo if t[2] == "alias"), "stripped": sum(1 for t in todo if t[2] == "alias_stripped")},
            "by_side": dict(Counter(t[3] for t in todo)), "by_reason": dict(Counter(t[4].split("：")[0] for t in todo).most_common(12)),
            "claims_added": added, "dry_run": not apply, "gate_version": version,
            "examples": [{"name": names.get(t[0]), "was": t[1]["revoked_from"]["matched_name"], "why": t[4][:50]} for t in todo[:25]],
            "after": summarize(res, drugs, trials_of, idx)}


NOT_DRUG_REASONS = ("只是剂量", "组别", "给药计划", "药类名", "对照、标准治疗")


COMPARATOR_PREFIX = re.compile(r"^\s*(?:(?:active|placebo|experimental|no)\s+)?(?:comparator|control|对照药?组?)\s*[:：]\s*", re.IGNORECASE)
UNIT_ONLY = re.compile(r"[\d.\-]*(?:mg|mcg|ug|g|ml|iu|kg|l|u)")


def code_like(name: str) -> bool:
    """长得像研发代号：一个词（字母、数字、连字符）、既有字母又有数字，不是剂量（3SC009、009-A1、1278863A、3804-250A）。"""
    n = (name or "").strip()
    return bool(re.fullmatch(r"[0-9A-Za-z\-]{3,}", n)) and bool(re.search(r"[A-Za-z]", n)) and bool(re.search(r"\d", n)) and not UNIT_ONLY.fullmatch(n.lower())


def classify_name(name: str, scheme: str = "name") -> tuple[str, str]:
    """新建药对象名字过筛：(not_drug_name / unsure / unchecked, 原因)。
    先去掉"Comparator: 某药""对照：某药"这类前缀再判；剂量、频次、组别、方案、药类 → not_drug_name；但长得像研发代号的、名字里带研发代号的改判拿不准；
    复方、说明性长句、疗效写法 → unsure；像药名的 → unchecked（还没核）。"""
    from disambiguation import name_gate

    n = COMPARATOR_PREFIX.sub("", name or "").strip() or (name or "")
    why = name_gate.garbage_reason(n, "own")
    if not why:
        return "unchecked", ""
    if code_like(n) or find_dev_codes(n) or (scheme == "dev_code" and why.startswith("只是剂量")):
        return "unsure", why
    return ("not_drug_name" if why.startswith(NOT_DRUG_REASONS) else "unsure"), why


def screen_new(engine, by: str = "", apply: bool = False, sample: int | None = None, seed: int = 20261202) -> dict:
    """12-02 新建的药对象（最新一条 drug.identity 是"新药"）过名字门，只追加地记 drug.name_check，不删：
    是剂量、频次、组别、方案、药类的 → not_drug_name（原话还在试验上）；拿不准的（复方、说明性长句、疗效写法、长得像研发代号的）→ unsure（进等人核清单）；
    像药名的 → unchecked（还没核）。已经有判定（短词表、模型、人）的不重判。--sample N --seed S 随机取一小批。"""
    from disambiguation import name_gate

    if apply and not by.strip():
        raise ValueError("--apply 要带 --by（谁执行的）")
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '300s'"))
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT i.subject_id AS oid, o.name, o.id_scheme FROM (SELECT DISTINCT ON (subject_id) subject_id, value, method FROM atlas_claims "
            "WHERE predicate = 'drug.identity' ORDER BY subject_id, claim_id DESC) i JOIN atlas_objects o ON o.object_id = i.subject_id "
            "WHERE i.value->>'status' = 'new' AND i.method <> 'reviewed' AND NOT EXISTS (SELECT 1 FROM (SELECT DISTINCT ON (subject_id) value FROM atlas_claims "
            "WHERE predicate = 'drug.name_check' AND subject_id = i.subject_id ORDER BY subject_id, claim_id DESC) n WHERE n.value->>'verdict' <> 'unchecked') "
            "LIMIT 500000"))]
    version = name_gate.load_gate()["version"]
    plan = []
    for r in rows:
        verdict, why = classify_name(r["name"], r["id_scheme"])
        plan.append((r["oid"], {"verdict": verdict, "by": "name_gate", "reason": why or "名字像药名，还没核", "gate": version}, r["name"]))
    total = Counter(p[1]["verdict"] for p in plan)
    batch = random_batch(plan, sample, seed)
    added, at = 0, _now()
    if apply and batch:
        with engine.begin() as conn:
            for oid, value, name in batch:
                added += append_claim(conn, {"subject_id": oid, "predicate": "drug.name_check", "method": "registry", "version_id": None,
                                             "quote": name[:300], "value": {**value, "applied_by": by.strip(), "at": at}})
    return {"new_objects": len(rows), "classes_if_all": {"not_drug_name": total["not_drug_name"], "unsure": total["unsure"], "unchecked": total["unchecked"]},
            "batch": len(batch), "batch_classes": dict(Counter(p[1]["verdict"] for p in batch)), "sample": sample, "seed": seed,
            "claims_added": added, "dry_run": not apply, "gate_version": version,
            "examples_not_drug": [p[2] for p in batch if p[1]["verdict"] == "not_drug_name"][:15],
            "examples_unsure": [p[2] for p in batch if p[1]["verdict"] == "unsure"][:15]}


def relabel_screen(engine, by: str = "", apply: bool = False, sample: int | None = None, seed: int = 20261202) -> dict:
    """已经标成"不是药名"的（名字门标的）按新规则重判一遍：长得像研发代号的改"拿不准"，"Comparator: 某药"去掉前缀后是药名的改"还没核"。
    只追加一条新标记，不改旧的；不动短词表、模型、人标的。"""
    from disambiguation import name_gate

    if apply and not by.strip():
        raise ValueError("--apply 要带 --by（谁执行的）")
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '300s'"))
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT n.subject_id AS oid, n.claim_id, o.name, o.id_scheme FROM (SELECT DISTINCT ON (subject_id) subject_id, claim_id, value FROM atlas_claims "
            "WHERE predicate = 'drug.name_check' ORDER BY subject_id, claim_id DESC) n JOIN atlas_objects o ON o.object_id = n.subject_id "
            "WHERE n.value->>'verdict' = 'not_drug_name' AND n.value->>'by' = 'name_gate' LIMIT 500000"))]
    version = name_gate.load_gate()["version"]
    flips = []
    for r in rows:
        verdict, why = classify_name(r["name"], r["id_scheme"])
        if verdict != "not_drug_name":
            flips.append((r["oid"], {"verdict": verdict, "by": "name_gate", "reason": why or "去掉前缀后名字像药名，还没核", "gate": version,
                                     "relabel_of": r["claim_id"]}, r["name"]))
    batch = random_batch(flips, sample, seed)
    added, at = 0, _now()
    if apply and batch:
        with engine.begin() as conn:
            for oid, value, name in batch:
                added += append_claim(conn, {"subject_id": oid, "predicate": "drug.name_check", "method": "registry", "version_id": None,
                                             "quote": name[:300], "value": {**value, "applied_by": by.strip(), "at": at}})
    return {"currently_not_drug_name": len(rows), "flip": len(flips), "flip_to": dict(Counter(f[1]["verdict"] for f in flips)), "batch": len(batch),
            "sample": sample, "seed": seed, "claims_added": added, "dry_run": not apply, "gate_version": version,
            "examples": [f[2] for f in flips][:20]}


# ── 抽检结果记录：整名全等、去盐后全等要抽检过了才许自动连（M68，12-02）────────────
AUDIT_FILE = Path("/data/atlas-audit/spot_check.jsonl")


def last_records(path: Path = AUDIT_FILE) -> dict:
    """每个大类最新一笔（没有小类的）抽检记录，带行号。revoke-layer 靠它。"""
    return {r["layer"]: {**r, "pass": _passes(r)} for r in _read_ledger(path) if not r.get("subclass")}


def revoke_layer(engine, layer: str, by: str, apply: bool = False, sample: int | None = None, seed: int = 20261202, path: Path = AUDIT_FILE) -> dict:
    """某一层最近一次抽检没过：把这一层现存的自动连撤成候选（转人工，step=spot_check_failed，进 drug_link 清单），追加不删，
    写清是哪次抽检没过（文件、行号、谁、哪天、错几条）和谁撤的、哪天。这一层没有"没过"的记录就拒绝。--sample N --seed S 随机一小批。"""
    if layer not in ("hard_id", "exact", "stripped"):
        raise ValueError("layer 要在 hard_id、exact、stripped 里")
    rec = last_records(path).get(layer)
    if not rec or rec["pass"]:
        raise ValueError(f"{layer} 这一层没有\"未过门\"的抽检记录，拒绝执行（先抽检、spot-record）")
    if apply and not by.strip():
        raise ValueError("--apply 要带 --by（谁执行的）")
    vias = [v for v, ly in LAYER_OF_VIA.items() if ly == layer]
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '300s'"))
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT i.subject_id AS oid, i.claim_id, i.value FROM (SELECT DISTINCT ON (subject_id) subject_id, claim_id, value, method FROM atlas_claims "
            "WHERE predicate = 'drug.identity' ORDER BY subject_id, claim_id DESC) i WHERE i.value->>'status' = 'matched' AND i.method <> 'reviewed' "
            "AND i.value->>'via' = ANY(:v) AND COALESCE(i.value->>'step', '') NOT IN ('merge_rule', 'extraction_fix', 'review', 'unmerge') LIMIT 500000"), {"v": vias})]
    plan = [(r["oid"], r) for r in rows]
    batch = random_batch(plan, sample, seed)
    at, added = _now(), 0
    if apply and batch:
        with engine.begin() as conn:
            for oid, r in batch:
                ov = r["value"]
                value = {"anchor": {"type": "human"}, "status": "human", "step": "spot_check_failed", "matched_name": ov.get("matched_name", ""),
                         "reason": f"{layer} 这一层最近一次抽检没过（抽 {rec['sampled']} 错 {rec['wrong']}），自动连撤成候选",
                         "candidates": [*ov.get("candidates", []), {"kind": (ov.get("anchor") or {}).get("type", ""), "ref": ov.get("matched_name", ""),
                                                                     "name": ov.get("matched_name", ""), "why_not_auto": "spot_check_failed"}][:10],
                         "checks": {"tumor_class": "na", "form": "na"}, "by": by.strip(), "at": at, "rule": f"revoke-layer {layer}",
                         "spot_check": {"file": str(path), "line": rec["line"], "layer": layer, "at": rec["at"], "by": rec["by"], "sampled": rec["sampled"], "wrong": rec["wrong"]},
                         "revoked_claim_id": r["claim_id"], "revoked_from": {"anchor": ov.get("anchor"), "via": ov.get("via")}}
                added += append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "value": value, "method": "registry", "version_id": None,
                                             "quote": value["reason"][:300]})
    return {"layer": layer, "failed_spot_check": {k: rec[k] for k in ("line", "at", "by", "sampled", "wrong")}, "existing_auto_links": len(plan),
            "revoke": len(batch), "sample": sample, "seed": seed, "claims_added": added, "dry_run": not apply}


def spot_record(layer: str, sampled: int, wrong: int, by: str, gate_version: str = "", path: Path = AUDIT_FILE,
                subclass: str | None = None, by_kind: str = "ai", unsure: int = 0, supplement: bool = False) -> dict:
    """抽检结果记一笔（只追加）。layer 是大类（hard_id/exact/stripped/merge_rule/public_id/dev_code）；按小类记就带 subclass（每个小类单独抽 200 条）。
    过门：错加拿不准合起来 ≤1 才算过（旧记录没有 unsure 的按 0 读）。
    by_kind：ai＝AI 抽检员（判没过算数；判过了要老师复看才算）；teacher＝老师从同一张表抽 30 条复看。
    attempt：同一小类 AI 抽检的第几轮。supplement=True：给这个小类最近一轮补记（把当时漏记的拿不准写进去），不算新的一轮，以补记为准。"""
    if not by.strip() or by_kind not in ("ai", "teacher"):
        raise ValueError("by 必填，by_kind 要是 ai 或 teacher")
    key = subclass or layer
    prior = [r for r in _read_ledger(path) if (r.get("subclass") or r["layer"]) == key]
    ai = [r for r in prior if r.get("by_kind", "ai") == "ai"]
    if supplement:
        if not ai:
            raise ValueError("这个小类还没有抽检记录，没法补记")
        attempt = ai[-1]["attempt"]
    else:
        attempt = len(ai) + (1 if by_kind == "ai" else 0)
        attempt = max([r.get("attempt", 0) for r in ai] + [0]) + 1 if by_kind == "ai" else attempt
    rec = {"layer": layer, "subclass": subclass, "sampled": sampled, "wrong": wrong, "unsure": unsure, "pass": wrong + unsure <= 1, "by": by.strip(),
           "by_kind": by_kind, "attempt": attempt, "at": _now(), "gate": gate_version}
    if supplement:
        rec["supplements"] = attempt
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def _passes(r: dict) -> bool:
    return r.get("wrong", 0) + r.get("unsure", 0) <= 1


def _read_ledger(path: Path = AUDIT_FILE) -> list[dict]:
    out = []
    if path.exists():
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip():
                out.append({**json.loads(line), "line": n})
    return out


MAX_ATTEMPTS = 3
STATE_TEXT = {"ai_pass_pending_teacher": "AI 抽检通过、待老师复看", "passed": "老师复看通过", "failed": "抽检没过", "closed_manual": "三次不过，归人核，不再试",
              "not_tried": "还没抽检"}


def subclass_states(path: Path = AUDIT_FILE) -> dict:
    """每个小类现在的状态：not_tried / failed / ai_pass_pending_teacher / passed / closed_manual（同一小类 AI 抽检三次不过就不再试）。
    错加拿不准合起来 ≤1 才算过；同一轮有补记的以最后一笔为准。"""
    by: dict[str, list] = {}
    for r in _read_ledger(path):
        if r.get("subclass"):
            by.setdefault(r["subclass"], []).append(r)
    out = {}
    for sc, recs in by.items():
        per_attempt: dict[int, dict] = {}
        for r in recs:
            if r.get("by_kind", "ai") == "ai":
                per_attempt[r.get("attempt", len(per_attempt) + 1)] = r
        fails = sum(1 for r in per_attempt.values() if not _passes(r))
        last = recs[-1]
        if last.get("by_kind", "ai") == "teacher":
            state = "passed" if _passes({**last, "unsure": last.get("unsure", 0)}) else "failed"
        elif _passes(last):
            state = "ai_pass_pending_teacher"
        else:
            state = "closed_manual" if fails >= MAX_ATTEMPTS else "failed"
        out[sc] = {"state": state, "text": STATE_TEXT[state], "attempts": len(per_attempt), "fails": fails,
                   "last": {k: last.get(k) for k in ("by", "by_kind", "at", "sampled", "wrong", "unsure", "line", "attempt")}}
    return out


def eligible_subclasses(path: Path = AUDIT_FILE) -> set[str]:
    """可以自动连的小类：AI 抽检通过（待老师复看，先用）或老师复看通过的。短代号一类永远不在里面。"""
    return {sc for sc, v in subclass_states(path).items() if v["state"] in ("ai_pass_pending_teacher", "passed") and sc != "dev_code/short"}


def audit_status(path: Path = AUDIT_FILE) -> dict:
    """给接口和页面：每个小类的状态和中文说明，另有汇总（几个小类在用、几个待老师复看）。"""
    st = subclass_states(path)
    return {"subclasses": st, "summary": {"auto_ok": sum(1 for v in st.values() if v["state"] in ("ai_pass_pending_teacher", "passed")),
                                           "pending_teacher": sum(1 for v in st.values() if v["state"] == "ai_pass_pending_teacher"),
                                           "passed": sum(1 for v in st.values() if v["state"] == "passed"),
                                           "closed_manual": sum(1 for v in st.values() if v["state"] == "closed_manual")}}


def tiers_passed(path: Path = AUDIT_FILE) -> set[str]:
    """（旧口径，按大类）每层最新一笔没有小类的抽检记录过了的层。"""
    last = {r["layer"]: r for r in _read_ledger(path) if not r.get("subclass")}
    return {k for k, r in last.items() if r["pass"]}


def _audit_fields(subclass: str, path: Path = AUDIT_FILE) -> dict:
    st = subclass_states(path).get(subclass)
    if not st:
        return {}
    return {"audit_state": st["state"], "audit": {"subclass": subclass, "ledger_file": str(path), "ledger_line": st["last"]["line"], "attempt": st["last"].get("attempt"),
                                                 "by": st["last"]["by"], "at": st["last"]["at"], "sampled": st["last"]["sampled"], "wrong": st["last"]["wrong"],
                                                 "unsure": st["last"].get("unsure", 0)}}


def promote_eligible(engine, cfg: dict, by: str, apply: bool = False, sample: int | None = None, seed: int = 20261202, path: Path = AUDIT_FILE) -> dict:
    """抽检过了的小类（eligible_subclasses：AI 抽检通过待老师复看、或老师复看通过）转自动连：重跑 resolve，这些小类的对上结果写一条新的 drug.identity
    （matched，带 audit_state，留账：哪个小类、账里哪一行、谁抽检的、谁转的、哪天）。只追加；规则并、人工复核过的不碰。--sample/--seed 随机小批。"""
    if apply and not by.strip():
        raise ValueError("--apply 要带 --by（谁执行的）")
    elig = eligible_subclasses(path)
    idx, drugs, trials_of, res, old = _resolve_all(engine, cfg)
    todo, at = [], _now()
    for oid, r in res.items():
        i = r["identity"]
        if i["status"] != "matched" or i.get("subclass") not in elig:
            continue
        o = old.get(oid)
        ov = (o or {}).get("value") or {}
        if o and (o["method"] == "reviewed" or ov.get("step") in ("merge_rule", "extraction_fix", "review", "review_follow", "unmerge")):
            continue
        if ov.get("status") == "matched" and ov.get("audit_state") and ov.get("anchor") == i["anchor"]:
            continue
        todo.append((oid, i))
    batch = random_batch(todo, sample, seed)
    added = 0
    if apply and batch:
        with engine.begin() as conn:
            for oid, i in batch:
                value = {**i, **_audit_fields(i["subclass"], path), "by": by.strip(), "at": at, "rule": "promote-eligible"}
                added += append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "value": value, "method": "public_db", "version_id": None,
                                             "quote": (i.get("matched_name") or i["reason"])[:300]})
    return {"eligible_subclasses": sorted(elig), "to_promote": len(todo), "batch": len(batch), "by_subclass": dict(Counter(i["subclass"] for _, i in batch)),
            "sample": sample, "seed": seed, "claims_added": added, "dry_run": not apply}


def demote_subclass(engine, subclass: str, by: str, note: str, apply: bool = False, sample: int | None = None, seed: int = 20261202) -> dict:
    """撤回转自动连：这个小类里已经转了自动连的（最新一条带 audit_state），追加一条回到候选（step=demoted，记谁、哪天、备注、撤的是哪条）。"""
    if not by.strip() or not note.strip():
        raise ValueError("要写 --by 和 --note")
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '300s'"))
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT i.subject_id AS oid, i.claim_id, i.value FROM (SELECT DISTINCT ON (subject_id) subject_id, claim_id, value, method FROM atlas_claims "
            "WHERE predicate = 'drug.identity' ORDER BY subject_id, claim_id DESC) i WHERE i.value->>'status' = 'matched' AND i.value->>'subclass' = :s "
            "AND i.value ? 'audit_state' AND i.method <> 'reviewed' LIMIT 500000"), {"s": subclass})]
    batch = random_batch([(r["oid"], r) for r in rows], sample, seed)
    added, at = 0, _now()
    if apply and batch:
        with engine.begin() as conn:
            for oid, r in batch:
                ov = r["value"]
                value = {"anchor": {"type": "human"}, "status": "human", "step": "demoted", "matched_name": ov.get("matched_name", ""), "candidate_of": ov.get("anchor"),
                         "reason": f"{subclass} 转自动连被撤回，回到候选：{note.strip()}", "subclass": subclass, "candidates": ov.get("candidates", []),
                         "checks": {"tumor_class": "na", "form": "na"}, "by": by.strip(), "at": at, "demotes_claim_id": r["claim_id"]}
                added += append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "value": value, "method": "registry", "version_id": None, "quote": note.strip()[:300]})
    return {"subclass": subclass, "promoted_now": len(rows), "demote": len(batch), "claims_added": added, "dry_run": not apply}


def restore_layer(engine, layer: str, by: str, apply: bool = False, sample: int | None = None, seed: int = 20261202) -> dict:
    """撤销 revoke-layer：这一层被撤成候选的（最新一条是 step=spot_check_failed），把撤之前那条的值原样再追加一遍（记谁、哪天、撤销的是哪条）。"""
    if apply and not by.strip():
        raise ValueError("--apply 要带 --by（谁执行的）")
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '300s'"))
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT i.subject_id AS oid, i.claim_id, i.value, (SELECT o.value FROM atlas_claims o WHERE o.claim_id = (i.value->>'revoked_claim_id')::bigint) AS original "
            "FROM (SELECT DISTINCT ON (subject_id) subject_id, claim_id, value FROM atlas_claims WHERE predicate = 'drug.identity' ORDER BY subject_id, claim_id DESC) i "
            "WHERE i.value->>'step' = 'spot_check_failed' AND i.value->>'rule' = :r LIMIT 500000"), {"r": f"revoke-layer {layer}"})]
    batch = random_batch([(r["oid"], r) for r in rows if r["original"]], sample, seed)
    at, added = _now(), 0
    if apply and batch:
        with engine.begin() as conn:
            for oid, r in batch:
                value = {**r["original"], "restored_by": by.strip(), "restored_at": at, "restores_claim_id": r["claim_id"]}
                added += append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "value": value, "method": "public_db", "version_id": None,
                                             "quote": "撤销撤回"})
    return {"layer": layer, "revoked_now": len(rows), "restore": len(batch), "claims_added": added, "dry_run": not apply}


def spot_check_simulated(engine, cfg: dict, n: int = SPOT_N, out: Path | None = None, seed: int = 20261202, layers_only: tuple | None = None) -> dict:
    """撤回前后都能看的抽检表（不写库）：重跑 resolve，对上的（含现在因为小类没过关而只出候选的）按小类各随机抽 n 条；格式同 spot_check，layer 列写小类。
    规则并一层读库里现有的。layers_only：只抽名字以这些开头的小类（如 exact,public_id）。"""
    import csv
    import random

    idx, drugs, trials_of, res, old = _resolve_all(engine, cfg)
    names = {d["object_id"]: d["name"] for d in drugs}
    layers: dict[str, list] = {}
    for oid, r in res.items():
        i = r["identity"]
        if i["status"] != "matched" or not i.get("subclass"):
            continue
        layers.setdefault(i["subclass"], []).append({"object_id": oid, "name": names[oid], "value": i, "anchor": i["anchor"]})
    merged = []
    for oid, o in old.items():
        if (o["value"] or {}).get("step") == "merge_rule" and (o["value"] or {}).get("status") == "matched":
            with engine.connect() as conn:
                nm = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id=:o"), {"o": oid}).scalar()
            merged.append({"object_id": oid, "name": nm, "value": o["value"], "anchor": o["value"].get("anchor") or {}})
    if merged:
        layers["merge_rule"] = merged
    rng, picked = random.Random(seed), []
    for name in sorted(layers):
        if layers_only and not name.startswith(tuple(layers_only)):
            continue
        items = layers[name]
        for r in sorted(rng.sample(items, min(n, len(items))), key=lambda x: x["object_id"]):
            a, v = r["anchor"], r["value"]
            picked.append({"layer": name, "object_id": r["object_id"], "name": r["name"], "matched_name": v.get("matched_name", ""),
                           "anchor": a.get("object_id") or a.get("code") or a.get("chembl_id") or ",".join(a.get("node_ids", [])[:2]),
                           "reason": v.get("reason", ""), "correct(是/否)": ""})
    if out:
        with Path(out).open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(picked[0]) if picked else ["layer"])
            w.writeheader()
            w.writerows(picked)
    return {"subclasses": {k: {"total": len(v), "sampled": min(n, len(v))} for k, v in sorted(layers.items()) if not layers_only or k.startswith(tuple(layers_only))},
            "out": str(out) if out else None}


# ── 命令行 ────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m core_engine.drug_identity")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("alias-index")
    r = sub.add_parser("resolve")
    r.add_argument("--from", dest="source", choices=["atlas", "census"], default="atlas")
    r.add_argument("--ncts")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--limit", type=int)
    r.add_argument("--objects", nargs="+", help="只认这几个药对象（验收用）")
    r.add_argument("--skeleton-version", type=int)
    e = sub.add_parser("explain")
    e.add_argument("name")
    e.add_argument("--aliases", default="")
    e.add_argument("--mesh", default="")
    e.add_argument("--text", default="")
    e.add_argument("--tumor", choices=["yes", "no"])
    e.add_argument("--skeleton-version", type=int)
    sub.add_parser("review-list")
    sp = sub.add_parser("spot-check")
    sp.add_argument("--n", type=int, default=SPOT_N)
    sp.add_argument("--out")
    sp.add_argument("--simulate", action="store_true", help="撤回前先看：重跑 resolve（不写库）后的各层抽样")
    sp.add_argument("--layers", help="只抽这几层，逗号分隔，如 hard_id,exact,stripped")
    sp.add_argument("--seed", type=int, default=20261202)
    rs = sub.add_parser("restore-layer")
    rs.add_argument("--layer", required=True)
    rs.add_argument("--by", default="")
    rs.add_argument("--apply", action="store_true")
    rs.add_argument("--sample", type=int)
    rs.add_argument("--seed", type=int, default=20261202)
    sub.add_parser("audit-status")
    pe = sub.add_parser("promote-eligible")
    pe.add_argument("--by", default="")
    pe.add_argument("--apply", action="store_true")
    pe.add_argument("--sample", type=int)
    pe.add_argument("--seed", type=int, default=20261202)
    pe.add_argument("--ledger")
    dm = sub.add_parser("demote-subclass")
    dm.add_argument("--subclass", required=True)
    dm.add_argument("--by", default="")
    dm.add_argument("--note", default="")
    dm.add_argument("--apply", action="store_true")
    dm.add_argument("--sample", type=int)
    dm.add_argument("--seed", type=int, default=20261202)
    rl = sub.add_parser("revoke-layer")
    rl.add_argument("--layer", required=True)
    rl.add_argument("--by", default="")
    rl.add_argument("--apply", action="store_true")
    rl.add_argument("--sample", type=int)
    rl.add_argument("--seed", type=int, default=20261202)
    rg = sub.add_parser("revoke-gate")
    rg.add_argument("--by", default="")
    rg.add_argument("--apply", action="store_true")
    rg.add_argument("--sample", type=int)
    rg.add_argument("--seed", type=int, default=20261202)
    rls = sub.add_parser("relabel-screen")
    rls.add_argument("--by", default="")
    rls.add_argument("--apply", action="store_true")
    rls.add_argument("--sample", type=int)
    rls.add_argument("--seed", type=int, default=20261202)
    sn = sub.add_parser("screen-new")
    sn.add_argument("--by", default="")
    sn.add_argument("--apply", action="store_true")
    sn.add_argument("--sample", type=int)
    sn.add_argument("--seed", type=int, default=20261202)
    sr = sub.add_parser("spot-record")
    sr.add_argument("--layer", required=True)
    sr.add_argument("--subclass")
    sr.add_argument("--by-kind", default="ai", choices=["ai", "teacher"])
    sr.add_argument("--sampled", type=int, required=True)
    sr.add_argument("--unsure", type=int, default=0, help="拿不准的条数；错加拿不准合起来 ≤1 才算过")
    sr.add_argument("--supplement", action="store_true", help="给这个小类最近一轮补记，不算新的一轮")
    sr.add_argument("--ledger", help="抽检账文件，默认 /data/atlas-audit/spot_check.jsonl")
    sr.add_argument("--wrong", type=int, required=True)
    sr.add_argument("--by", required=True)
    v = sub.add_parser("review")
    v.add_argument("--drug", required=True)
    v.add_argument("--anchor", required=True)
    v.add_argument("--evidence", default="")
    v.add_argument("--by", default="")
    k = sub.add_parser("relink")
    k.add_argument("--old", type=int, required=True)
    k.add_argument("--new", type=int, required=True)
    args = p.parse_args(argv)
    from db.session import get_engine

    engine, cfg = get_engine(), load_config()
    try:
        if args.command == "alias-index":
            out = build_alias_index(engine)
        elif args.command == "review-list":
            out = review_list(engine)
        elif args.command == "spot-check":
            out = (spot_check_simulated(engine, cfg, args.n, Path(args.out) if args.out else None, args.seed,
                                        tuple(args.layers.split(",")) if args.layers else None) if args.simulate
                   else spot_check(engine, args.n, Path(args.out) if args.out else None))
        elif args.command == "revoke-gate":
            out = revoke_gate(engine, cfg, args.by, args.apply, args.sample, args.seed)
        elif args.command == "restore-layer":
            out = restore_layer(engine, args.layer, args.by, args.apply, args.sample, args.seed)
        elif args.command == "audit-status":
            out = audit_status()
        elif args.command == "promote-eligible":
            out = promote_eligible(engine, cfg, args.by, args.apply, args.sample, args.seed, Path(args.ledger) if args.ledger else AUDIT_FILE)
        elif args.command == "demote-subclass":
            out = demote_subclass(engine, args.subclass, args.by, args.note, args.apply, args.sample, args.seed)
        elif args.command == "revoke-layer":
            out = revoke_layer(engine, args.layer, args.by, args.apply, args.sample, args.seed)
        elif args.command == "relabel-screen":
            out = relabel_screen(engine, args.by, args.apply, args.sample, args.seed)
        elif args.command == "screen-new":
            out = screen_new(engine, args.by, args.apply, args.sample, args.seed)
        elif args.command == "spot-record":
            from disambiguation import name_gate

            out = spot_record(args.layer, args.sampled, args.wrong, args.by, name_gate.load_gate()["version"], subclass=args.subclass, by_kind=args.by_kind, unsure=args.unsure,
                              supplement=args.supplement, **({"path": Path(args.ledger)} if args.ledger else {}))
        elif args.command == "review":
            out = review(engine, args.drug, args.anchor, args.evidence, args.by)
        elif args.command == "relink":
            out = relink(engine, args.old, args.new)
        elif args.command == "explain":
            with engine.connect() as conn:
                idx = load_index(conn, args.skeleton_version)
            mesh = [m for m in args.mesh.split(",") if m]
            tumor = {"yes": True, "no": False}.get(args.tumor) if args.tumor else (tumor_of(mesh, [], "", cfg) if mesh else None)
            code = code_of(args.name)
            obj = {"object_id": "explain:" + args.name, "name": args.name, "id_scheme": "dev_code" if code else "name", "id_value": code or normalize_name(args.name)}
            ctx = {"aliases": [a for a in args.aliases.split(",") if a], "tumor": tumor, "text": f"{args.name} {args.text}"}
            res = resolve_one(obj, ctx, idx, cfg)
            out = {"name": args.name, "identity": res["identity"], "method": res["method"], "steps": [[s, str(x)[:300]] for s, x in res["step_log"]]}
        else:
            ncts = [x.strip().upper() for x in Path(args.ncts).read_text().split() if x.strip()] if args.ncts else []
            dry = args.dry_run or args.source == "census"
            with engine.connect() as conn:
                idx = load_index(conn, args.skeleton_version)
                drugs, trials_of = drugs_from_census(conn, ncts, cfg) if args.source == "census" else drugs_from_atlas(conn, cfg, args.limit, args.objects)
            res = resolve_many(drugs, idx, cfg)
            out = summarize(res, drugs, trials_of, idx)
            out["dry_run"] = dry
            if not dry:
                out["claims_added"] = write_identity(engine, res, eligible_subclasses())
        out["db"] = engine.url.database
    except Exception as ex:  # 不打印连接串
        logger.error(f"[drug_identity] 失败：{type(ex).__name__}：{ex}")
        print(json.dumps({"error": f"{args.command}_failed", "kind": type(ex).__name__, "message": str(ex)[:300]}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
