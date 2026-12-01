"""
药对象返工（M52，产品 12-01 补）：老路子建的药重判、不干净的代号对象、已知要合并的对子。默认只读（dry-run），--apply 才写说法。

  python -m core_engine.drug_recheck old-route [--apply]    只出现在 trial.studies（老路子）、没出现在任何 trial.test_drugs 里的药对象，
                                                            用 M10 的规则重判；判不过的写 drug.name_check：M10 什么都不建的标 is_drug_name=false（不计入"药多少个"）；M10 建成别的对象的只记 other_spelling，不标不是药名
  python -m core_engine.drug_recheck dirty-codes            研发代号对象里看着不干净的（逗号、细胞系、佐剂等），只列清单，不写（判法等产品定）
  python -m core_engine.drug_recheck merge-known [--apply]  按 ontology/drug_merges.json 合并（写 drug.identity，anchor 指向主药对象，来路 reviewed）
不删对象，说法表只追加。批准文号对已上市药（卡 12-01 第 4 件）这里没有做：数据来源和落点还没定，见交付说明。
"""
import argparse
import json
import re
import sys
from pathlib import Path

from loguru import logger
from sqlalchemy import text

from core_engine.objects import append_claim, load_drug_words, test_drugs_of

MERGES_FILE = Path(__file__).resolve().parents[1] / "ontology" / "drug_merges.json"
SQL_TIMEOUT = "120s"
DIRTY = re.compile(r"[,;]|\b(cell|cells|line|adjuvant|vaccine|dose|regimen)\b|\)\s*$|^\(|[-_]$", re.IGNORECASE)


def m10_judge(name: str, words: dict | None = None) -> list[str]:
    """一个干预名称交给 M10 的试验组药规则，返回它会建的药对象编号（空＝M10 认为不是药）。"""
    facts = {"interventions": [{"name": name, "type": "DRUG"}], "arm_groups": []}
    drugs, _ = test_drugs_of(facts, words or load_drug_words())
    return [d["object_id"] for d in drugs]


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


def recheck_old_route(engine, apply: bool = False) -> dict:
    words = load_drug_words()
    with engine.begin() as conn:
        cands = old_route_candidates(conn)
    passed, failed = [], []
    for c in cands:
        ids = m10_judge(c["name"], words)
        if c["object_id"] in ids:
            passed.append(c["object_id"])
            continue
        # 两种判不过：M10 什么都不建（不是药名）；M10 建的是别的对象（同一个药的另一种写法，如 Acetaminophen tablets）——后一种不是"不是药名"
        verdict = "not_a_drug_name" if not ids else "other_spelling"
        reason = "M10 规则认为不是药名" if not ids else "M10 规则把它写成别的药对象：" + ", ".join(ids)
        failed.append({"object_id": c["object_id"], "name": c["name"], "verdict": verdict, "reason": reason, "m10_object_ids": ids})
    added = 0
    if apply and failed:
        with engine.begin() as conn:
            for f in failed:
                added += append_claim(conn, {"subject_id": f["object_id"], "predicate": "drug.name_check", "method": "registry",
                                             "value": {"is_drug_name": f["verdict"] != "not_a_drug_name", "verdict": f["verdict"], "reason": f["reason"],
                                           "m10_object_ids": f["m10_object_ids"]},
                                             "version_id": None, "quote": f["name"][:300]})
    return {"candidates": len(cands), "pass": len(passed), "fail": len(failed), "not_a_drug_name": sum(1 for f in failed if not f["m10_object_ids"]),
            "rewritten_elsewhere": sum(1 for f in failed if f["m10_object_ids"]), "claims_added": added, "dry_run": not apply,
            "fail_list": failed[:300]}


def dirty_code_candidates(engine, limit: int = 20000) -> dict:
    with engine.begin() as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))
        rows = conn.execute(text("SELECT object_id, id_value, name FROM atlas_objects WHERE kind = 'drug' AND id_scheme = 'dev_code' "
                                 "ORDER BY object_id LIMIT :l"), {"l": limit}).all()
    hits = [{"object_id": r.object_id, "code": r.id_value, "name": r.name} for r in rows if DIRTY.search(r.name or "")]
    return {"dev_code_objects": len(rows), "suspicious": len(hits), "list": hits[:200]}


def merge_known(engine, apply: bool = False, by: str = "M52 返工（产品 12-01）") -> dict:
    from core_engine.drug_identity import review

    spec = json.loads(MERGES_FILE.read_text(encoding="utf-8"))["merges"]
    out = []
    for m in spec:
        for d in m["drugs"]:
            with engine.connect() as conn:
                have = {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": [d, m["into"]]})}
            row = {"drug": d, "into": m["into"], "both_exist": len(have) == 2, "evidence": m["evidence"]}
            if apply and row["both_exist"]:
                row["result"] = review(engine, d, "object:" + m["into"], m["evidence"], by)
            out.append(row)
    return {"merges": out, "dry_run": not apply}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m core_engine.drug_recheck")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("old-route", "merge-known"):
        sub.add_parser(name).add_argument("--apply", action="store_true")
    sub.add_parser("dirty-codes")
    args = p.parse_args(argv)
    from db.session import get_engine

    engine = get_engine()
    try:
        if args.command == "old-route":
            out = recheck_old_route(engine, args.apply)
        elif args.command == "dirty-codes":
            out = dirty_code_candidates(engine)
        else:
            out = merge_known(engine, args.apply)
        out["db"] = engine.url.database
    except Exception as ex:
        logger.error(f"[drug_recheck] 失败：{type(ex).__name__}")
        print(json.dumps({"error": f"{args.command}_failed", "kind": type(ex).__name__, "message": str(ex)[:300]}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
