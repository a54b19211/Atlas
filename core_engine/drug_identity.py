"""
药名消歧（M52）：把登记库试验组药的名字认到骨架里的药、我们已有的药，或新建骨架外的药；结果记成药对象上的 drug.identity 说法。
流程在 disambiguation/drug_flow.py；这里管读库、造查找表、写说法、汇总、复核、换骨架版本后重对。

  python -m core_engine.drug_identity alias-index                       从 trial.drug_aliases 说法重建药别名查找表
  python -m core_engine.drug_identity resolve [--from atlas|census] [--ncts 文件] [--dry-run] [--limit N] [--skeleton-version N]
  python -m core_engine.drug_identity explain 名字 [--aliases a,b] [--mesh D…,D…] [--text 原文] [--tumor yes|no]
  python -m core_engine.drug_identity review-list | review --drug … --anchor … --evidence … --by …
  python -m core_engine.drug_identity relink --old N --new N
经 scripts/atlas.sh run 跑（临时库见交付说明）。最后一行是 JSON，带 db（当前库名）。
"""
import argparse
import json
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


def drugs_from_atlas(conn, cfg: dict, limit: int | None = None) -> tuple[list[dict], dict]:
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
    for oid in sorted(trials_of)[: limit or None]:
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
    return {"auto_linked": {"hard_id": via["public_id"] + via["code"], "exact": via["alias"], "stripped": via["alias_stripped"]},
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


def _pending_spot(i: dict) -> dict:
    """整名全等、去盐后全等的层抽检还没过：只出候选（转人工，step=pending_spot_check），原来对上的当候选。"""
    return {**i, "status": "human", "anchor": {"type": "human"}, "step": "pending_spot_check",
            "reason": "整名全等和去盐后全等只算规则，抽检还没过，先出候选", "candidates": [*i.get("candidates", []), {
                "kind": (i.get("anchor") or {}).get("type", ""), "ref": i.get("matched_name", ""), "name": i.get("matched_name", ""), "why_not_auto": "spot_check_pending"}][:10]}


def write_identity(engine, res: dict[str, dict], passed: set[str] | None = None) -> int:
    """passed：抽检过了的层（见 tiers_passed）。给了就按它办：整名全等、去盐后全等没过的层不写自动连，写候选。不给（None）不拦。"""
    added = 0
    with engine.begin() as conn:
        for oid, r in res.items():
            last = _latest(conn, oid, "drug.identity") or {}
            if last.get("method") == "reviewed" or (last.get("value") or {}).get("step") in ("merge_rule", "extraction_fix"):
                continue  # 人工复核过的、按规则并过的（drug_recheck merge-rule）不被自动结果盖掉
            i = r["identity"]
            if passed is not None and i.get("status") == "matched" and ((i.get("via") == "alias" and "exact" not in passed)
                                                                          or (i.get("via") == "alias_stripped" and "stripped" not in passed)):
                i = _pending_spot(i)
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


def screen_new(engine, by: str = "", apply: bool = False, sample: int | None = None, seed: int = 20261202) -> dict:
    """12-02 新建的药对象（最新一条 drug.identity 是"新药"）过名字门，只追加地记 drug.name_check，不删：
    是剂量、频次、组别、方案、药类的 → not_drug_name（原话还在试验上）；拿不准的（复方、说明性长句、疗效写法）→ unsure（进等人核清单）；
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
        why = name_gate.garbage_reason(r["name"], "own")
        if not why:
            verdict = "unchecked"
        elif why.startswith(NOT_DRUG_REASONS) and not (r["id_scheme"] == "dev_code" and why.startswith("只是剂量")):
            verdict = "not_drug_name"
        else:
            verdict = "unsure"
        if verdict == "not_drug_name" and find_dev_codes(r["name"]):
            verdict = "unsure"  # 名字里带研发代号的是"药加说明"，不当垃圾，交人看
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


# ── 抽检结果记录：整名全等、去盐后全等要抽检过了才许自动连（M68，12-02）────────────
AUDIT_FILE = Path("/data/atlas-audit/spot_check.jsonl")


def spot_record(layer: str, sampled: int, wrong: int, by: str, gate_version: str = "", path: Path = AUDIT_FILE) -> dict:
    """人判完一层的抽检表后记一笔：谁、哪天、抽了几条、错了几条。每层连错不超过 1 条算过。文件只追加。"""
    if layer not in ("hard_id", "exact", "stripped", "merge_rule") or not by.strip():
        raise ValueError("layer 要在 hard_id/exact/stripped/merge_rule 里，by 必填")
    rec = {"layer": layer, "sampled": sampled, "wrong": wrong, "pass": wrong <= 1, "by": by.strip(), "at": _now(), "gate": gate_version}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def tiers_passed(path: Path = AUDIT_FILE) -> set[str]:
    """每层最新一笔抽检记录过了的层。"""
    last = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                last[r["layer"]] = r
    return {k for k, r in last.items() if r["pass"]}


def spot_check_simulated(engine, cfg: dict, n: int = SPOT_N, out: Path | None = None, seed: int = 20261202) -> dict:
    """撤回和新门之后的抽检表（不写库）：重跑 resolve 的结果里，自动连上的各层每层随机抽 n 条；格式同 spot_check。规则并一层读库里现有的。"""
    import csv
    import random

    idx, drugs, trials_of, res, old = _resolve_all(engine, cfg)
    names = {d["object_id"]: d["name"] for d in drugs}
    layers: dict[str, list] = {"hard_id": [], "exact": [], "stripped": [], "merge_rule": []}
    for oid, r in res.items():
        i = r["identity"]
        if i["status"] != "matched":
            continue
        a = i["anchor"]
        row = {"object_id": oid, "name": names[oid], "value": i, "anchor": a}
        if i.get("via") in ("public_id", "code"):
            layers["hard_id"].append(row)
        elif i.get("via") == "alias":
            layers["exact"].append(row)
        elif i.get("via") == "alias_stripped":
            layers["stripped"].append(row)
    for oid, o in old.items():
        if (o["value"] or {}).get("step") == "merge_rule" and (o["value"] or {}).get("status") == "matched":
            with engine.connect() as conn:
                nm = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id=:o"), {"o": oid}).scalar()
            layers["merge_rule"].append({"object_id": oid, "name": nm, "value": o["value"], "anchor": o["value"].get("anchor") or {}})
    rng, picked = random.Random(seed), []
    for name, items in layers.items():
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
    return {"layers": {k: {"total": len(v), "sampled": min(n, len(v))} for k, v in layers.items()}, "out": str(out) if out else None}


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
    rg = sub.add_parser("revoke-gate")
    rg.add_argument("--by", default="")
    rg.add_argument("--apply", action="store_true")
    rg.add_argument("--sample", type=int)
    rg.add_argument("--seed", type=int, default=20261202)
    sn = sub.add_parser("screen-new")
    sn.add_argument("--by", default="")
    sn.add_argument("--apply", action="store_true")
    sn.add_argument("--sample", type=int)
    sn.add_argument("--seed", type=int, default=20261202)
    sr = sub.add_parser("spot-record")
    sr.add_argument("--layer", required=True)
    sr.add_argument("--sampled", type=int, required=True)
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
            out = (spot_check_simulated(engine, cfg, args.n, Path(args.out) if args.out else None) if args.simulate
                   else spot_check(engine, args.n, Path(args.out) if args.out else None))
        elif args.command == "revoke-gate":
            out = revoke_gate(engine, cfg, args.by, args.apply, args.sample, args.seed)
        elif args.command == "screen-new":
            out = screen_new(engine, args.by, args.apply, args.sample, args.seed)
        elif args.command == "spot-record":
            from disambiguation import name_gate

            out = spot_record(args.layer, args.sampled, args.wrong, args.by, name_gate.load_gate()["version"])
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
                drugs, trials_of = drugs_from_census(conn, ncts, cfg) if args.source == "census" else drugs_from_atlas(conn, cfg, args.limit)
            res = resolve_many(drugs, idx, cfg)
            out = summarize(res, drugs, trials_of, idx)
            out["dry_run"] = dry
            if not dry:
                out["claims_added"] = write_identity(engine, res, tiers_passed())
        out["db"] = engine.url.database
    except Exception as ex:  # 不打印连接串
        logger.error(f"[drug_identity] 失败：{type(ex).__name__}：{ex}")
        print(json.dumps({"error": f"{args.command}_failed", "kind": type(ex).__name__, "message": str(ex)[:300]}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
