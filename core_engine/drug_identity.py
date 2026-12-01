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


def write_identity(engine, res: dict[str, dict]) -> int:
    added = 0
    with engine.begin() as conn:
        for oid, r in res.items():
            last = _latest(conn, oid, "drug.identity") or {}
            if last.get("method") == "reviewed" or (last.get("value") or {}).get("step") in ("merge_rule", "extraction_fix"):
                continue  # 人工复核过的、按规则并过的（drug_recheck merge-rule）不被自动结果盖掉
            i = r["identity"]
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
            out = spot_check(engine, args.n, Path(args.out) if args.out else None)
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
                out["claims_added"] = write_identity(engine, res)
        out["db"] = engine.url.database
    except Exception as ex:  # 不打印连接串
        logger.error(f"[drug_identity] 失败：{type(ex).__name__}：{ex}")
        print(json.dumps({"error": f"{args.command}_failed", "kind": type(ex).__name__, "message": str(ex)[:300]}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
