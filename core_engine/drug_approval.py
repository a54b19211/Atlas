"""
批准文号对已上市药（M52，产品 12-01 夜第 6 条）：只认化学药品目录集（fabric 里的 cde_hymlj），对上以后在药对象上记一条新说法 drug.approval_no。

  python -m core_engine.drug_approval run --confirm-quiet [--apply]   读目录集 → 英文药名对药对象 → （--apply）追加说法；默认只打印数

怎么读：和全球试验同一条路——fabric 本机读接口 GET /api/fabric/records（source_id=cde_hymlj，mode=current，游标翻页），
单连接、页间隔、页数/条数/时长上限、禁读标记文件，都用 global_trials 里的那一套（闸、取页函数、配置）。不直连 fabric 库，不发外站请求。
字段：fabric 抽取器给的 extra 键（fetch/extractors/cde.py）：name_cn、name_en、ingredient(s)、brand_en、dosage_form、strength、
approval_no（批准文号/注册证号）、approved_on、holder。接口返回里 extra 在 facts 还是 extra 下，没有在真数据上核过（读数据要等禁读标记取下、
项目经理放开），代码两处都认；第一次跑先用 --pages 1 看一页，字段不对就停，不猜。
对药：目录集的英文名（name_en；没有再用活性成分里的英文）经 M10 的清洗（clean_generic_name，去剂型、剂量）后，和药对象的 id_value（按名字建的）完全相同才对上；
不做模糊、不用中文名（中文通用名对药是另开的卡）。对上的药对象记 drug.approval_no：{"items": [{approval_no, name_cn, name_en, dosage_form, holder, version_id}]}，
method=registry，quote 是目录集原文那几行；同一个药多个批准文号都记。
"""
import argparse
import json
import re
import sys
import time

from sqlalchemy import text

from core_engine import global_trials as gt
from core_engine.objects import append_claim, clean_generic_name, load_drug_words, normalize_name

SOURCE_ID = "cde_hymlj"
LIMITS = {"max_pages": 400, "max_items": 40000, "max_seconds": 3600}
ASCII_PART = re.compile(r"[A-Za-z][A-Za-z0-9 ,'\-()/.]+")


def extra_of(item: dict) -> dict:
    return item.get("extra") or (item.get("facts") or {}).get("extra") or item.get("facts") or {}


def row_of(item: dict) -> dict | None:
    e = extra_of(item)
    if not e.get("approval_no"):
        return None
    return {"approval_no": str(e["approval_no"]).strip(), "name_cn": e.get("name_cn", ""), "name_en": e.get("name_en", ""),
            "ingredients": e.get("ingredients") or ([e["ingredient"]] if e.get("ingredient") else []), "dosage_form": e.get("dosage_form", ""),
            "holder": e.get("holder", ""), "version_id": item.get("version_id")}


def english_names(row: dict) -> list[str]:
    """目录集一行里能当英文药名的：name_en；没有就取活性成分里写成英文的。"""
    if row["name_en"]:
        return [row["name_en"]]
    return [p.strip() for p in row["ingredients"] if p and ASCII_PART.fullmatch(p.strip())]


def match_rows(rows: list[dict], drugs: dict[str, str], words: dict | None = None) -> dict[str, list[dict]]:
    """drugs：id_value（按名字建的药）→ 对象编号。返回 对象编号 → 对上的目录集行（去重）。"""
    words = words or load_drug_words()
    out: dict[str, list[dict]] = {}
    for r in rows:
        for n in english_names(r):
            oid = drugs.get(clean_generic_name(n, words)) or drugs.get(normalize_name(n))
            if oid:
                items = out.setdefault(oid, [])
                if r["approval_no"] not in {i["approval_no"] for i in items}:
                    items.append({k: r[k] for k in ("approval_no", "name_cn", "name_en", "dosage_form", "holder", "version_id")})
                break
    return out


def read_catalog(cfg: dict, confirm: bool, fetch=None, sleep=time.sleep, now=time.time, max_pages: int | None = None) -> tuple[list[dict], dict]:
    gt.gate(cfg, confirm)
    fetch = fetch or gt.make_fetcher(cfg, sleep)
    params = {"source_id": SOURCE_ID, "is_demo": "false", "mode": "current", "limit": cfg["page_limit"],
              "cutoff": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()}
    rows, pages, scanned, started, why = [], 0, 0, now(), "done"
    try:
        while True:
            if pages >= (max_pages or LIMITS["max_pages"]) or scanned >= LIMITS["max_items"] or now() - started >= LIMITS["max_seconds"]:
                why = "limit"
                break
            if pages % cfg["hold_check_every_pages"] == 0 and gt.hold_active(cfg):
                why = "hold_file"
                break
            body = fetch("/api/fabric/records", params)
            for item in body.get("items", []):
                scanned += 1
                r = row_of(item)
                if r:
                    rows.append(r)
            pages += 1
            if not body.get("next_cursor"):
                break
            params = {**params, "cursor": body["next_cursor"]}
            sleep(cfg["page_interval_seconds"])
    finally:
        if hasattr(fetch, "close"):
            fetch.close()
    return rows, {"pages": pages, "scanned": scanned, "with_approval_no": len(rows), "stopped": why}


def run(engine, cfg: dict, confirm: bool, apply: bool = False, fetch=None, max_pages: int | None = None) -> dict:
    rows, stat = read_catalog(cfg, confirm, fetch, max_pages=max_pages)
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '60s'"))
        drugs = {r.id_value: r.object_id for r in conn.execute(text(
            "SELECT object_id, id_value FROM atlas_objects WHERE kind = 'drug' AND id_scheme = 'name' LIMIT 200000"))}
    matched = match_rows(rows, drugs)
    added = 0
    if apply and stat["stopped"] == "done":
        with engine.begin() as conn:
            for oid, items in matched.items():
                added += append_claim(conn, {"subject_id": oid, "predicate": "drug.approval_no", "method": "registry",
                                             "value": {"items": sorted(items, key=lambda i: i["approval_no"])}, "version_id": None,
                                             "quote": "; ".join(f"{i['approval_no']} {i['name_en'] or i['name_cn']}" for i in items)[:300]})
    return {**stat, "drug_objects_matched": len(matched), "approval_nos": sum(len(v) for v in matched.values()), "claims_added": added,
            "dry_run": not apply}


def main(argv=None) -> int:
    from db.session import get_engine

    ap = argparse.ArgumentParser(prog="python -m core_engine.drug_approval")
    ap.add_argument("command", choices=["run"])
    ap.add_argument("--confirm-quiet", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--pages", type=int)
    args = ap.parse_args(argv)
    try:
        out = run(get_engine(), gt.load_config(), args.confirm_quiet, args.apply, max_pages=args.pages)
    except gt.Refused as e:
        print(json.dumps({"error": "refused", "reason": e.reason}, ensure_ascii=False))
        return e.code
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
