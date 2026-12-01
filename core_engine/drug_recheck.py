"""
药对象返工（M52，产品 12-01 补，12-01 夜裁定后）。默认只读（dry-run），--apply / --run 才写说法。说法表只追加（tidy-names 例外，见下）。

  merge-rule [--apply]     老路子药（只在 trial.studies 里、不在任何试验组药里）：去掉剂型和剂量后名字和 M10 建的那个对象完全相同才并；
                           写 drug.identity（anchor 指向主对象，step=merge_rule，注明"按规则并"）；原对象留着。不完全相同的不并，只列出来
  name-judge [--run] [--limit N]   "是不是一个具体的药名"：所有按名字建的药对象（id_scheme=name）加 ontology/drug_name_words.json 的 extra 各问一次自建模型，
                           记 drug.name_check（verdict 是 drug_name / not_drug_name / unsure，标模型判定）；短词表上的名字直接判不是药名，不问模型。
                           不带 --run 只数：范围、已判过、短词表命中、要调用模型的次数
  sample [--n 100] [--out 文件]    从已判结果里随机抽样（固定种子）出一份 CSV 给人看
  tidy-names [--apply]     研发代号对象的名字去掉剂型、剂量、方案后缀（对象编号不动）。--apply 会改 atlas_objects.name（旧值在输出里留底）——这是唯一改旧行的一步
  possible-same [--apply]  按 ontology/drug_merges.json 的 possibly_same 记"可能是同一个，待人核"（drug.possibly_same），不合并
  fix-extraction [--apply] 代号抽取修正后旧对象指向新对象（CP945→CP945598，注明抽取修正）
  unmerge-rule --by --note [--object] [--apply]  撤销按规则并（整批或单个），追加不删
  name-aliases [--apply]   BAY948862、ONT380：名字不动，括号里的叫法记成一条别名 drug.alias
  dirty-codes              只列研发代号对象里看着不干净的
不删对象。批准文号见 core_engine/drug_approval.py。
"""
import argparse
import csv
import json
import random
import re
import sys
from pathlib import Path

from loguru import logger
from sqlalchemy import text

from core_engine.objects import append_claim, clean_generic_name, load_drug_words, normalize_name, test_drugs_of, tidy_name

ONTOLOGY = Path(__file__).resolve().parents[1] / "ontology"
MERGES_FILE = ONTOLOGY / "drug_merges.json"
NAME_WORDS_FILE = ONTOLOGY / "drug_name_words.json"
SQL_TIMEOUT = "120s"
DIRTY = re.compile(r"[,;]|\b(cell|cells|line|lysates?|adjuvant|vaccine|dose|regimen)\b|\)\s*$|^\(|[-_]$", re.IGNORECASE)
DOSE = re.compile(r"(?<![a-z0-9])\d+(?:\.\d+)?\s*(?:mg|g|mcg|ug|µg|ml|iu|%)(?![a-z])|\s\d+(?:\.\d+)?$", re.IGNORECASE)

NAME_PROMPT = """名称：{name}
这是不是一个具体的药（化学药、生物制品、疫苗、基因或细胞治疗产品，或研发代号对应的药）的名字？
标准治疗、安慰剂、手术、放疗、检查、行为干预、器械、一类药的泛称、饮食或细胞系试剂都不算。
只输出 JSON：{{"verdict": "yes 或 no 或 unsure", "reason": "一句话理由"}}"""
VERDICTS = {"yes": "drug_name", "no": "not_drug_name", "unsure": "unsure"}


def load_name_words(path: Path = NAME_WORDS_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ── M10 重判和按规则并 ────────────────────────────────────────────────
def m10_judge(name: str, words: dict | None = None) -> list[str]:
    """一个干预名称交给 M10 的试验组药规则，返回它会建的药对象编号（空＝M10 什么都不建）。"""
    facts = {"interventions": [{"name": name, "type": "DRUG"}], "arm_groups": []}
    drugs, _ = test_drugs_of(facts, words or load_drug_words())
    return [d["object_id"] for d in drugs]


def spelling_key(name: str, words: dict, cfg: dict) -> str:
    """去掉剂型和剂量以后的名字（规范化小写）：两个对象的 key 完全相同才算同一个写法。"""
    from disambiguation.drug_flow import strip_forms

    n = DOSE.sub(" ", normalize_name(name))
    n = re.sub(r"\s+", " ", n).strip()
    return clean_generic_name(strip_forms(n, cfg) or n, words)


def old_route_candidates(conn, limit: int = 100000) -> list[dict]:
    conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))
    rows = conn.execute(text(
        "WITH s AS (SELECT DISTINCT ON (subject_id) value FROM atlas_claims WHERE predicate = 'trial.studies' ORDER BY subject_id, claim_id DESC), "
        "t AS (SELECT DISTINCT ON (subject_id) value FROM atlas_claims WHERE predicate = 'trial.test_drugs' ORDER BY subject_id, claim_id DESC), "
        "a AS (SELECT DISTINCT d->>'object_id' AS oid FROM s, jsonb_array_elements(s.value) d), "
        "b AS (SELECT DISTINCT d->>'object_id' AS oid FROM t, jsonb_array_elements(t.value->'drugs') d) "
        "SELECT o.object_id, o.id_scheme, o.id_value, o.name FROM atlas_objects o JOIN a ON a.oid = o.object_id "
        "WHERE o.kind = 'drug' AND NOT EXISTS (SELECT 1 FROM b WHERE b.oid = o.object_id) ORDER BY o.object_id LIMIT :l"), {"l": limit})
    return [dict(r._mapping) for r in rows]


def plan_merge_rule(conn, cfg: dict) -> dict:
    """只读：老路子药里哪些按规则并、哪些不并（含原因）。"""
    words = load_drug_words()
    cands = old_route_candidates(conn)
    judged = [(c, m10_judge(c["name"], words)) for c in cands]
    targets = sorted({i for _, ids in judged if len(ids) == 1 for i in ids})
    info = {r.object_id: r.name for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": targets})} if targets else {}
    merge, keep, pass_ = [], [], 0
    for c, ids in judged:
        if c["object_id"] in ids:
            pass_ += 1
        elif len(ids) != 1:
            keep.append({"object_id": c["object_id"], "name": c["name"], "why": "M10 什么都不建" if not ids else "M10 拆成多个药", "m10": ids})
        elif ids[0] not in info:
            keep.append({"object_id": c["object_id"], "name": c["name"], "why": "M10 建的那个对象在对象册里还不存在", "m10": ids})
        elif spelling_key(c["name"], words, cfg) != spelling_key(info[ids[0]], words, cfg):
            keep.append({"object_id": c["object_id"], "name": c["name"], "why": "去掉剂型和剂量后名字不完全相同", "m10": ids})
        else:
            merge.append({"object_id": c["object_id"], "name": c["name"], "into": ids[0], "into_name": info[ids[0]]})
    return {"candidates": len(cands), "pass": pass_, "merge": merge, "not_merged": keep}


def _today() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def merge_by_rule(engine, cfg: dict, apply: bool = False, by: str = "") -> dict:
    """按规则并（第一条死规则）。--apply 要写清谁（--by）；说法里记 by、at、规则名和批次，撤销用 unmerge-rule（见下）。"""
    if apply and not by.strip():
        raise ValueError("--apply 要带 --by（谁执行的）")
    with engine.begin() as conn:
        plan = plan_merge_rule(conn, cfg)
    added, at = 0, _today()
    if apply and plan["merge"]:
        with engine.begin() as conn:
            for m in plan["merge"]:
                ident = {"anchor": {"type": "object", "object_id": m["into"]}, "status": "matched", "step": "merge_rule",
                         "reason": "按规则并：去掉剂型和剂量后名字和 M10 建的对象完全相同", "matched_name": m["into_name"], "candidates": [],
                         "checks": {"tumor_class": "na", "form": "na"}, "rule": "strip_form_dose_exact", "by": by.strip(), "at": at,
                         "batch": at[:10]}
                added += append_claim(conn, {"subject_id": m["object_id"], "predicate": "drug.identity", "value": ident, "method": "registry",
                                             "version_id": None, "quote": m["name"][:300]})
    return {"candidates": plan["candidates"], "pass": plan["pass"], "merge": len(plan["merge"]), "not_merged": len(plan["not_merged"]),
            "claims_added": added, "dry_run": not apply, "merge_list": plan["merge"], "not_merged_list": plan["not_merged"][:300]}


# ── 是不是一个具体的药名（自建模型）──────────────────────────────────
def short_list_hit(name: str, words: dict) -> bool:
    w = load_name_words()
    key = normalize_name(name)
    return key in {normalize_name(x) for x in w["not_a_drug_exact"]} or clean_generic_name(name, words) in {normalize_name(x) for x in w["not_a_drug_exact"]}


def ask_name(name: str) -> dict:
    """问一次自建模型；答不出或调用失败返回 unsure。"""
    from config.settings import APP
    from core_engine.cloud_api_client import qwen_extract_structured

    out = qwen_extract_structured(NAME_PROMPT.format(name=name), system_prompt="你是医药行业药物名称助手。直接输出纯 JSON，不要解释。")
    verdict = VERDICTS.get(str((out or {}).get("verdict") or "").strip().lower(), "unsure")
    return {"verdict": verdict, "reason": str((out or {}).get("reason") or "")[:300], "model": APP.LLM_MODEL_NAME}


def name_scope(conn, limit: int = 100000) -> list[dict]:
    conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))
    extra = load_name_words().get("extra_objects", [])
    return [dict(r._mapping) for r in conn.execute(text(
        "SELECT o.object_id, o.name, (SELECT value FROM atlas_claims c WHERE c.subject_id = o.object_id AND c.predicate = 'drug.name_check' "
        "ORDER BY c.claim_id DESC LIMIT 1) AS judged FROM atlas_objects o WHERE o.kind = 'drug' AND (o.id_scheme = 'name' OR o.object_id = ANY(:x)) "
        "ORDER BY o.object_id LIMIT :l"), {"x": extra, "l": limit})]


def name_judge(engine, run: bool = False, limit: int | None = None, ask=None) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    from core_engine.census import LLM_WORKERS

    words = load_drug_words()
    with engine.begin() as conn:
        scope = name_scope(conn)
    todo = [r for r in scope if not r["judged"] or (r["judged"] or {}).get("verdict") == "unchecked"]  # "还没核"的不算判过
    direct = [r for r in todo if short_list_hit(r["name"], words)]
    direct_ids = {r["object_id"] for r in direct}
    asked = [r for r in todo if r["object_id"] not in direct_ids][: limit or None]
    out = {"scope": len(scope), "already_judged": len(scope) - len(todo), "short_list_hits": len(direct), "model_calls_needed": len(asked),
           "run": run, "claims_added": 0, "failed": 0}
    if not run:
        return out
    ask = ask or ask_name

    def one(r):
        try:
            return r, ask(r["name"])
        except Exception as e:  # noqa: BLE001  一次出错不拖垮整批：记失败，下次重问
            logger.warning(f"[name_judge] 问模型出错（{type(e).__name__}）")
            return r, None

    with ThreadPoolExecutor(LLM_WORKERS) as pool:
        answers = list(pool.map(one, asked))
    with engine.begin() as conn:
        for r in direct:
            out["claims_added"] += append_claim(conn, {"subject_id": r["object_id"], "predicate": "drug.name_check", "method": "registry",
                                                       "value": {"verdict": "not_drug_name", "by": "short_list", "reason": "短词表：标准治疗、安慰剂这类"},
                                                       "version_id": None, "quote": r["name"][:300]})
        for r, a in answers:
            if a is None:
                out["failed"] += 1
                continue
            out["claims_added"] += append_claim(conn, {"subject_id": r["object_id"], "predicate": "drug.name_check", "method": "model",
                                                       "value": {"verdict": a["verdict"], "by": "model", "reason": a["reason"], "model": a["model"]},
                                                       "version_id": None, "quote": r["name"][:300]})
    return out


def sample(engine, n: int = 100, out: Path | None = None, seed: int = 20261201) -> dict:
    """已判结果里随机抽 n 个给人看（固定种子，同一批每次抽到同样的）。"""
    with engine.begin() as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT DISTINCT ON (c.subject_id) c.subject_id AS object_id, o.name, c.value->>'verdict' AS verdict, c.value->>'by' AS by, "
            "c.value->>'reason' AS reason FROM atlas_claims c JOIN atlas_objects o ON o.object_id = c.subject_id "
            "WHERE c.predicate = 'drug.name_check' ORDER BY c.subject_id, c.claim_id DESC LIMIT 100000"))]
    picked = sorted(random.Random(seed).sample(rows, min(n, len(rows))), key=lambda r: r["object_id"])
    if out:
        with Path(out).open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["object_id", "name", "verdict", "by", "reason"])
            w.writeheader()
            w.writerows(picked)
    return {"judged_total": len(rows), "sampled": len(picked), "out": str(out) if out else None,
            "by_verdict": {v: sum(1 for r in rows if r["verdict"] == v) for v in sorted({r["verdict"] for r in rows})}}


# ── 不干净的代号对象、待人核的对子 ────────────────────────────────────
def dirty_code_candidates(engine, limit: int = 20000) -> dict:
    with engine.begin() as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))
        rows = conn.execute(text("SELECT object_id, id_value, name FROM atlas_objects WHERE kind = 'drug' AND id_scheme = 'dev_code' "
                                 "ORDER BY object_id LIMIT :l"), {"l": limit}).all()
    hits = [{"object_id": r.object_id, "code": r.id_value, "name": r.name} for r in rows if DIRTY.search(r.name or "")]
    return {"dev_code_objects": len(rows), "suspicious": len(hits), "list": hits[:200]}


def tidy_names(engine, apply: bool = False) -> dict:
    words = load_drug_words()
    changes = []
    for h in dirty_code_candidates(engine)["list"]:
        new = tidy_name(h["name"], words)
        if new != h["name"]:
            changes.append({"object_id": h["object_id"], "old": h["name"], "new": new})
    if apply and changes:
        with engine.begin() as conn:
            for c in changes:
                conn.execute(text("UPDATE atlas_objects SET name = :n WHERE object_id = :o AND kind = 'drug' AND id_scheme = 'dev_code'"),
                             {"n": c["new"], "o": c["object_id"]})
    return {"changed": len(changes), "list": changes, "dry_run": not apply}


def unmerge_rule(engine, by: str, note: str, object_id: str | None = None, apply: bool = False) -> dict:
    """撤销按规则并：对象最新一条 drug.identity 是 step=merge_rule 的，追加一条"回到新药"（step=unmerge，来路 reviewed，记谁、哪天、备注、撤的是哪条）。
    不指定对象就是全部按规则并的（整批撤）。原来那条不改不删，读侧最新一条算数，药数立刻恢复。"""
    if not by.strip() or not note.strip():
        raise ValueError("撤销要写 --by 和 --note")
    with engine.begin() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT i.subject_id, i.claim_id, i.value FROM (SELECT DISTINCT ON (subject_id) subject_id, claim_id, value FROM atlas_claims "
            "WHERE predicate = 'drug.identity' ORDER BY subject_id, claim_id DESC) i WHERE i.value->>'step' = 'merge_rule' "
            "AND (CAST(:o AS text) IS NULL OR i.subject_id = :o) ORDER BY i.subject_id LIMIT 100000"), {"o": object_id})]
        added = 0
        if apply:
            for r in rows:
                ident = {"anchor": {"type": "new"}, "status": "new", "step": "unmerge", "reason": f"撤销按规则并（{by.strip()}）：{note.strip()}",
                         "matched_name": "", "candidates": [], "checks": {"tumor_class": "na", "form": "na"}, "by": by.strip(), "at": _today(),
                         "undone_claim_id": r["claim_id"]}
                added += append_claim(conn, {"subject_id": r["subject_id"], "predicate": "drug.identity", "value": ident, "method": "reviewed",
                                             "version_id": None, "quote": note.strip()[:300]})
    return {"rule_merges": len(rows), "claims_added": added, "dry_run": not apply, "objects": [r["subject_id"] for r in rows[:50]]}


def possible_same(engine, apply: bool = False) -> dict:
    spec = json.loads(MERGES_FILE.read_text(encoding="utf-8")).get("possibly_same", [])
    out = []
    for m in spec:
        with engine.connect() as conn:
            have = {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": [m["drug"], m["with"]]})}
        row = {"drug": m["drug"], "with": m["with"], "both_exist": len(have) == 2}
        if apply and row["both_exist"]:
            with engine.begin() as conn:
                row["added"] = append_claim(conn, {"subject_id": m["drug"], "predicate": "drug.possibly_same", "method": "registry",
                                                   "value": {"object_id": m["with"], "status": "待人核", "evidence": m["evidence"]},
                                                   "version_id": None, "quote": m["evidence"][:300]})
        out.append(row)
    return {"pairs": out, "dry_run": not apply}


def fix_extraction(engine, apply: bool = False) -> dict:
    """代号抽取修正后，旧对象指向新对象（drug.identity，step=extraction_fix，注明"抽取修正"）。新对象还不存在（没重抽）就只报、不写。"""
    spec = json.loads(MERGES_FILE.read_text(encoding="utf-8")).get("extraction_fixes", [])
    out = []
    for m in spec:
        with engine.connect() as conn:
            have = {r[0]: r[1] for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": [m["old"], m["new"]]})}
        row = {"old": m["old"], "new": m["new"], "old_exists": m["old"] in have, "new_exists": m["new"] in have}
        if apply and row["old_exists"] and row["new_exists"]:
            ident = {"anchor": {"type": "object", "object_id": m["new"]}, "status": "matched", "step": "extraction_fix",
                     "reason": "抽取修正：" + m["note"], "matched_name": have[m["new"]], "candidates": [], "checks": {"tumor_class": "na", "form": "na"}}
            with engine.begin() as conn:
                row["added"] = append_claim(conn, {"subject_id": m["old"], "predicate": "drug.identity", "value": ident, "method": "registry",
                                                   "version_id": None, "quote": m["note"][:300]})
        out.append(row)
    return {"fixes": out, "dry_run": not apply}


def paren_aliases(name: str) -> list[str]:
    """名字结尾括号里的叫法（按逗号、分号拆开）；没有括号返回空。"""
    m = re.search(r"\(([^()]*)\)\s*$", name or "")
    return [x.strip() for x in re.split(r"[,;]", m.group(1)) if x.strip()] if m else []


def name_aliases(engine, apply: bool = False) -> dict:
    """括号里是另一个叫法的代号对象（BAY948862、ONT380）：名字不动，括号里的叫法记成一条别名说法 drug.alias。对象清单在 drug_merges.json 的 name_aliases。"""
    ids = json.loads(MERGES_FILE.read_text(encoding="utf-8")).get("name_aliases", [])
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": ids})]
    out = []
    for r in rows:
        al = paren_aliases(r["name"])
        row = {"object_id": r["object_id"], "name": r["name"], "aliases": al}
        if apply and al:
            with engine.begin() as conn:
                row["added"] = append_claim(conn, {"subject_id": r["object_id"], "predicate": "drug.alias", "method": "registry",
                                                   "value": {"aliases": al, "from": "name_parenthesis"}, "version_id": None, "quote": r["name"][:300]})
        out.append(row)
    return {"objects": out, "dry_run": not apply}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m core_engine.drug_recheck")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("merge-rule", "tidy-names", "possible-same", "fix-extraction", "name-aliases"):
        q = sub.add_parser(name)
        q.add_argument("--apply", action="store_true")
        if name == "merge-rule":
            q.add_argument("--by", default="")
    u = sub.add_parser("unmerge-rule")
    u.add_argument("--by", required=True)
    u.add_argument("--note", required=True)
    u.add_argument("--object")
    u.add_argument("--apply", action="store_true")
    j = sub.add_parser("name-judge")
    j.add_argument("--run", action="store_true")
    j.add_argument("--limit", type=int)
    s = sub.add_parser("sample")
    s.add_argument("--n", type=int, default=100)
    s.add_argument("--out")
    sub.add_parser("dirty-codes")
    args = p.parse_args(argv)
    from db.session import get_engine

    engine = get_engine()
    try:
        if args.command == "merge-rule":
            from core_engine.drug_identity import load_config

            out = merge_by_rule(engine, load_config(), args.apply, args.by)
        elif args.command == "unmerge-rule":
            out = unmerge_rule(engine, args.by, args.note, args.object, args.apply)
        elif args.command == "name-judge":
            out = name_judge(engine, args.run, args.limit)
        elif args.command == "sample":
            out = sample(engine, args.n, Path(args.out) if args.out else None)
        elif args.command == "tidy-names":
            out = tidy_names(engine, args.apply)
        elif args.command == "possible-same":
            out = possible_same(engine, args.apply)
        elif args.command == "fix-extraction":
            out = fix_extraction(engine, args.apply)
        elif args.command == "name-aliases":
            out = name_aliases(engine, args.apply)
        else:
            out = dirty_code_candidates(engine)
        out["db"] = engine.url.database
    except Exception as ex:
        logger.error(f"[drug_recheck] 失败：{type(ex).__name__}")
        print(json.dumps({"error": f"{args.command}_failed", "kind": type(ex).__name__, "message": str(ex)[:300]}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
