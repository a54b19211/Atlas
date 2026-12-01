"""美国药监局完整回应函和召回里的公司：判国别、非完整回应函的信建对象（M23 配套）。

来源（只读 fabric 的读接口 census.iter_fabric_records）：
  fda_crl                 完整回应函库；信件类型 letter_type 为 COMPLETE RESPONSE 的是完整回应函，其余的是别的信
  fda_api_enforcement     召回；原件字段 extra.recalling_firm、extra.country（FDA 自己写的国家）
一、判国别：公司名 → 规范化名 → census.judge_sponsor_countries（判申办方国家的同一段：查缓存 atlas_org_country_cache，
   没有的问模型一次、结果写回缓存）。这里不用"复核前不算中国"：模型判成 CN/HK/MO 就算中国，needs_review 不看。
   要问的名字：完整回应函的公司；召回里 FDA 国家字段是 China、Taiwan 的企业（M23 只读这两类召回）。
二、非完整回应函的信：每封一个 regulatory 对象，写法照药审中心四张名单（regulatory.py）：
   对象号 regulatory:fda_list:crl:<fabric 记录号>；说法 reg.list（fda_crl）、reg.stage（信件类型原文）、reg.applicant（公司）、
   reg.accept_no（申请号原文）、reg.dates（信函日期），method=registry，version_id 是 fabric 版本号，source_date 是信函日期。
三、读：lookup_countries(names)：已复核的用复核国家，其次缓存里模型答案，再次申办方表里的国家；缓存里没有的不返回。

  python -m core_engine.fda_company sync --dry-run | --run     （经 scripts/atlas.sh run）
--dry-run 只读：数名字、数缓存里已有多少、列非完整回应函的信有多少封、各是什么类型，不问模型、不写库。
--run 才问模型、写缓存、建对象。可重复跑：缓存里有的不再问，对象和说法同值不再追加。
"""
import json
import sys
from collections import Counter
from datetime import datetime, timezone

from loguru import logger
from sqlalchemy import text

from core_engine import objects
from core_engine.census import CN_CODES, CACHE_TABLES, iter_fabric_records, judge_sponsor_countries

CRL_SOURCE = "fda_crl"
RECALL_SOURCE = "fda_api_enforcement"
COMPLETE = "COMPLETE RESPONSE"
RECALL_COUNTRIES = ("China", "Taiwan")  # M23 只读这两类召回；别的国家的召回不判
LIST_CODE = "fda_crl"
CACHE = "atlas_org_country_cache"


def _s(value) -> str:
    return str(value).strip() if value is not None else ""


def _facts(item: dict) -> dict:
    return item.get("facts") or {}


def crl_of(item: dict) -> dict:
    f = _facts(item)
    nums = [_s(n) for n in (f.get("application_numbers") or []) if _s(n)]
    return {"company": _s(f.get("company_name")), "letter_type": _s(f.get("letter_type")), "numbers": nums,
            "letter_date": _s(f.get("letter_date")), "file_name": _s(f.get("file_name"))}


def recall_firm(item: dict) -> tuple[str, str]:
    """(企业名, FDA 国家字段)。"""
    f = _facts(item)
    x, st = f.get("extra") or {}, f.get("structured") or {}
    return _s(x.get("recalling_firm") or st.get("manufacturer")), _s(x.get("country"))


def letter_day(item: dict) -> str | None:
    """信函日期：先取来源公布日，没有就把美式写法（July 9, 2026 / 07/09/2026）转成 YYYY-MM-DD。"""
    stated = item.get("source_published_at")
    stated = stated.get("value") if isinstance(stated, dict) else stated
    day = objects._day(_s(stated)) if stated else None
    if day:
        return day
    raw = _s(_facts(item).get("letter_date"))
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


# ── 一条 fabric 版本 → 要问的名字 / 要建的对象（纯函数，不连库）─────────────────
def letter_plan(item: dict) -> dict | None:
    """非完整回应函的信 → {object, claims}；完整回应函、没有记录号返回 None。"""
    crl = crl_of(item)
    rid = _s(item.get("source_record_id"))
    if not rid or crl["letter_type"].upper() == COMPLETE:
        return None
    oid = objects.object_id("regulatory", "fda_list", f"crl:{rid}")
    obj = {"object_id": oid, "kind": "regulatory", "id_scheme": "fda_list", "id_value": f"crl:{rid}", "name": crl["company"]}
    day, claims = letter_day(item), []

    def claim(predicate, value, quote):
        claims.append({"subject_id": oid, "predicate": predicate, "value": value, "quote": quote, "method": "registry",
                       "version_id": item["version_id"], "source_date": day})

    claim("reg.list", LIST_CODE, crl["file_name"] or LIST_CODE)
    if crl["letter_type"]:
        claim("reg.stage", crl["letter_type"], crl["letter_type"])
    if crl["company"]:
        claim("reg.applicant", crl["company"], crl["company"])
    if crl["numbers"]:
        raw = "、".join(crl["numbers"])
        claim("reg.accept_no", raw, raw)
    if crl["letter_date"] or day:
        claim("reg.dates", {"letter_date": day or crl["letter_date"]}, crl["letter_date"])
    return {"object": obj, "claims": claims, "letter_type": crl["letter_type"] or "(空)"}


def collect(records) -> dict:
    """翻完两个来源，返回 {names: {规范化名: 名称}, from_crl, from_recall, letters: [letter_plan], crl_total, recall_total}。
    records(source_id) 交出该来源的版本条目。"""
    names: dict[str, str] = {}
    out = {"names": names, "from_crl": set(), "from_recall": set(), "letters": [], "crl_total": 0, "recall_total": 0,
           "crl_complete": 0}
    for item in records(CRL_SOURCE):
        out["crl_total"] += 1
        crl = crl_of(item)
        plan = letter_plan(item)
        if plan:
            out["letters"].append(plan)
        elif crl["letter_type"].upper() == COMPLETE:
            out["crl_complete"] += 1
            norm = objects.normalize_name(crl["company"], org=True)
            if norm:
                names.setdefault(norm, crl["company"])
                out["from_crl"].add(norm)
    for item in records(RECALL_SOURCE):
        out["recall_total"] += 1
        firm, country = recall_firm(item)
        norm = objects.normalize_name(firm, org=True)
        if norm and country in RECALL_COUNTRIES:
            names.setdefault(norm, firm)
            out["from_recall"].add(norm)
    return out


def fabric_records(cutoff: str | None = None):
    cutoff = cutoff or datetime.now(timezone.utc).isoformat()
    return lambda source: iter_fabric_records(cutoff, source_id=source)


# ── 读库 ──────────────────────────────────────────────────────────────
def cached_norms(engine, norms: list[str]) -> set[str]:
    """缓存里已有答案的规范化名（只读）。"""
    assert CACHE in CACHE_TABLES
    have: set[str] = set()
    with engine.connect() as conn:
        for i in range(0, len(norms), 2000):
            have.update(r[0] for r in conn.execute(
                text(f"SELECT name_norm FROM {CACHE} WHERE name_norm = ANY(:n)"), {"n": norms[i:i + 2000]}))
    return have


def existing_objects(engine, ids: list[str]) -> set[str]:
    with engine.connect() as conn:
        return {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": ids})}


def lookup_countries(names: list[str], engine=None) -> list[dict]:
    """GET /api/census/company-countries：每个名字一条 {name, name_norm, country, method, reason}；
    method：reviewed（人工复核）、model（缓存里的模型答案）、sponsor_table（申办方表里的国家）；国家判不出（unknown）也返回、method 照实写；
    缓存和申办方表里都没有的名字不返回（调用方当"没判过"）。"""
    from db.session import get_engine

    engine = engine or get_engine()
    by_norm: dict[str, str] = {}
    for name in names:
        by_norm.setdefault(objects.normalize_name(name, org=True), name)
    norms = sorted(n for n in by_norm if n)
    if not norms:
        return []
    answers, table = {}, {}
    with engine.connect() as conn:
        answers = {r.name_norm: r for r in conn.execute(
            text(f"SELECT name_norm, country, reason FROM {CACHE} WHERE name_norm = ANY(:n)"), {"n": norms})}
        table = {r.name_norm: r for r in conn.execute(
            text("SELECT name_norm, country, reviewed_country, reviewed_at FROM atlas_sponsors WHERE name_norm = ANY(:n)"),
            {"n": norms})}
    out = []
    for norm in norms:
        a, t = answers.get(norm), table.get(norm)
        if t is not None and t.reviewed_at is not None and (t.reviewed_country or t.country):
            country, method, reason = t.reviewed_country or t.country, "reviewed", ""
        elif a is not None and a.country != "unknown":
            country, method, reason = a.country, "model", a.reason or ""
        elif t is not None and t.country and t.country != "unknown":
            country, method, reason = t.country, "sponsor_table", ""
        elif a is not None:
            country, method, reason = "unknown", "model", a.reason or ""
        else:
            continue
        out.append({"name": by_norm[norm], "name_norm": norm, "country": country, "method": method, "reason": reason})
    return out


# ── 写库 ──────────────────────────────────────────────────────────────
def write_letters(engine, letters: list[dict], dry_run: bool) -> dict:
    """建对象、追加说法（一个事务）。dry_run 只读：数会建多少对象、多少条说法。"""
    ids = [p["object"]["object_id"] for p in letters]
    have = existing_objects(engine, ids) if ids else set()
    new_objects, claims_added = 0, 0
    with engine.begin() as conn:
        for plan in letters:
            obj = plan["object"]
            new_objects += obj["object_id"] not in have
            if not dry_run:
                objects._upsert_object(conn, obj)
            for c in plan["claims"]:
                if dry_run:
                    claims_added += not objects.same_claim(objects._latest(conn, c["subject_id"], c["predicate"]), c)
                else:
                    claims_added += objects.append_claim(conn, c)
    return {"letters": len(letters), "new_objects": new_objects, "claims_added": claims_added}


def sync(engine=None, dry_run: bool = True, records=None, ask=None) -> dict:
    from db.session import get_engine

    engine = engine or get_engine()
    got = collect(records or fabric_records())
    names = got["names"]
    have = cached_norms(engine, sorted(names))
    result = {"dry_run": dry_run, "crl_total": got["crl_total"], "crl_complete": got["crl_complete"],
              "recall_total": got["recall_total"], "names": len(names), "names_from_crl": len(got["from_crl"]),
              "names_from_recall": len(got["from_recall"]),
              "names_in_both": len(got["from_crl"] & got["from_recall"]), "cached": len(have), "to_ask": len(names) - len(have),
              "other_letters": dict(Counter(p["letter_type"] for p in got["letters"]))}
    if not dry_run:
        judged, stats = judge_sponsor_countries(engine, names, ask)
        result["asked"], result["ask_failed"], result["ask_seconds"] = stats["asked"], stats["failed"], stats["seconds"]
        result["china"] = sum(j["country"] in CN_CODES for j in judged.values())
        result["unknown"] = sum(j["country"] == "unknown" for j in judged.values())
    result.update(write_letters(engine, got["letters"], dry_run))
    return result


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.fda_company")
    sub = parser.add_subparsers(dest="command", required=True).add_parser("sync", help="判公司国别、非完整回应函的信建对象")
    mode = sub.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="只读：数名字、缓存、信的类型，不问模型、不写库")
    mode.add_argument("--run", action="store_true", help="问模型、写缓存、建对象")
    args = parser.parse_args(argv)
    try:
        result = sync(dry_run=not args.run)
    except Exception as e:  # 不带令牌、连接串，只打印错误类型
        logger.error(f"[fda_company] 失败：{type(e).__name__}")
        print(json.dumps({"error": "sync_failed", "kind": type(e).__name__}))
        return 1
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
