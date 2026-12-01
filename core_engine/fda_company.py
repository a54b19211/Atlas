"""美国药监局完整回应函和召回里的公司：判国别、非完整回应函的信建对象（M23 配套）。

来源（只读 fabric 的读接口 census.iter_fabric_records）：
  fda_crl                 完整回应函库；信件类型 letter_type 为 COMPLETE RESPONSE 的是完整回应函，其余的是别的信
  fda_api_enforcement     召回；原件字段 extra.recalling_firm、extra.country（FDA 自己写的国家）
一、判国别：公司名 → 规范化名 → census.judge_sponsor_countries（判申办方国家的同一段：查缓存 atlas_org_country_cache，
   没有的问模型一次、结果写回缓存）。12-02 裁定：模型判成 CN/HK/MO 的进 M60 等人核清单最前面（模型判为中国、待人核），人确认后才算中国企业；
   判成别国的记模型判定、未复核，不进清单。申办方表里没有的名：建 org 对象、追加 org.country 说法（method=model，needs_review，
   review_status，via=fda）和标记说法 org.fda_company（清单按它找，V064 有索引）；最新一条已是人工复核的不盖。申办方表里有的名走原来的清单。
   要问的名字：完整回应函的公司；召回里 FDA 国家字段是 China、Taiwan 的企业（M23 只读这两类召回）。
二、非完整回应函的信：每封一个 regulatory 对象，写法照药审中心四张名单（regulatory.py）：
   对象号 regulatory:fda_list:crl:<fabric 记录号>；说法 reg.list（fda_crl）、reg.stage（信件类型原文）、reg.applicant（公司）、
   reg.accept_no（申请号原文）、reg.dates（信函日期），method=registry，version_id 是 fabric 版本号，source_date 是信函日期。
三、读：lookup_countries(names)：每个名返回 country、method、review_state。
   review_state（M68：review_kind 是 web_search/model 的申办方表复核行不算人复核，method 记 web_search/model，中国的算 pending）：confirmed＝人复核成中国（或申办方表按 M7 口径本来就不要复核的中国）；pending＝模型判为中国、待人核；
   rejected＝模型判为中国、人复核成了别国；null＝不是中国（模型判定、未复核，或人复核成别国而模型也没判中国）。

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
from core_engine.global_trials import review_status

CRL_SOURCE = "fda_crl"
RECALL_SOURCE = "fda_api_enforcement"
COMPLETE = "COMPLETE RESPONSE"
RECALL_COUNTRIES = ("China", "Taiwan")  # M23 只读这两类召回；别的国家的召回不判
LIST_CODE = "fda_crl"
MARK = "org.fda_company"
PENDING_REASON = "模型判为中国、待人核"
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


def org_id_of(norm: str) -> str:
    return objects.object_id("org", "registry_name", norm)


def lookup_countries(names: list[str], engine=None) -> list[dict]:
    """GET /api/census/company-countries：每个名字一条 {name, name_norm, country, method, reason, review_state}。
    取数顺序：人工复核（申办方表的复核结论，或 org 对象上最新一条 org.country 是 reviewed）→ 申办方表里的国家（不是 unknown 时）→
    缓存里的模型答案。method：reviewed、sponsor_table、model。review_state 见模块说明。缓存和申办方表里都没有的名字不返回。"""
    from db.session import get_engine

    engine = engine or get_engine()
    by_norm: dict[str, str] = {}
    for name in names:
        by_norm.setdefault(objects.normalize_name(name, org=True), name)
    norms = sorted(n for n in by_norm if n)
    if not norms:
        return []
    with engine.connect() as conn:
        answers = {r.name_norm: r for r in conn.execute(
            text(f"SELECT name_norm, country, reason FROM {CACHE} WHERE name_norm = ANY(:n)"), {"n": norms})}
        table = {r.name_norm: r for r in conn.execute(
            text("SELECT name_norm, country, needs_review, reviewed_country, reviewed_at, review_kind FROM atlas_sponsors "
                 "WHERE name_norm = ANY(:n)"), {"n": norms})}
        claims = {r.subject_id: r for r in conn.execute(
            text("SELECT DISTINCT ON (subject_id) subject_id, value, method FROM atlas_claims "
                 "WHERE subject_id = ANY(:o) AND predicate = 'org.country' ORDER BY subject_id, claim_id DESC"),
            {"o": [org_id_of(n) for n in norms]})}
    out = []
    for norm in norms:
        a, t, c = answers.get(norm), table.get(norm), claims.get(org_id_of(norm))
        model_cn = a is not None and a.country in CN_CODES
        reviewed = None
        if t is not None and t.reviewed_at is not None and (t.reviewed_country or t.country):
            reviewed = t.reviewed_country or t.country
        elif c is not None and c.method == "reviewed" and (c.value or {}).get("country"):
            reviewed = c.value["country"]
        if reviewed:
            kind = t.review_kind if t is not None and t.reviewed_at is not None else "human"  # 说法里的复核是人写的
            if kind in ("web_search", "model"):  # M68：国别口径不变，但不是人核的：中国的待人核，不算 confirmed
                state = "pending" if reviewed in CN_CODES else None
                country, method, reason = reviewed, kind, ""
            else:
                state = "confirmed" if reviewed in CN_CODES else ("rejected" if model_cn else None)
                country, method, reason = reviewed, "reviewed", ""
        elif t is not None and t.country and t.country != "unknown":
            country, method, reason = t.country, "sponsor_table", ""
            state = ("pending" if t.needs_review else "confirmed") if country in CN_CODES else None
        elif a is not None:
            country, method, reason = a.country, "model", a.reason or ""
            state = "pending" if country in CN_CODES else None
        else:
            continue
        out.append({"name": by_norm[norm], "name_norm": norm, "country": country, "method": method, "reason": reason,
                    "review_state": state})
    return out


def pending_rows(conn) -> list[dict]:
    """给 M60 等人核清单（judgments.pending）用的行：这里 --run 写进来的、申办方表外的公司，最新一条 org.country 不是人复核的、
    国家是 CN/HK/MO。形状同清单里 kind=country 的行，另加 first=True（排在最前）和 source。"""
    rows = conn.execute(text(
        "SELECT m.subject_id, o.name FROM (SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate = :mark) m "
        "JOIN atlas_objects o ON o.object_id = m.subject_id "
        "JOIN LATERAL (SELECT c.value, c.method FROM atlas_claims c WHERE c.subject_id = m.subject_id "
        "AND c.predicate = 'org.country' ORDER BY c.claim_id DESC LIMIT 1) l ON TRUE "
        "WHERE l.method <> 'reviewed' AND l.value->>'country' = ANY(:cn) ORDER BY o.name, m.subject_id"),
        {"mark": MARK, "cn": list(CN_CODES)}).all()
    return [{"kind": "country", "object": {"id": r[0], "name": r[1]}, "other": None, "reason": PENDING_REASON, "trials": 0,
             "ncts": [], "first": True, "source": "fda_company"} for r in rows]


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


def write_orgs(engine, names: dict[str, str], judged: dict, sources: dict[str, list[str]]) -> dict:
    """申办方表外的名：建 org 对象、追加 org.country 说法（模型判定，带 needs_review 和 review_status）和 org.fda_company 标记。
    调用失败的（unknown 且没有理由）不写；最新一条已是人工复核的不盖。同值不重复追加，可重复跑。"""
    written, pending = 0, 0
    with engine.begin() as conn:
        for norm, name in names.items():
            j = judged.get(norm)
            if j is None or j["in_sponsor_table"] or (j["country"] == "unknown" and not j["reason"]):
                continue
            oid = org_id_of(norm)
            objects._upsert_object(conn, {"object_id": oid, "kind": "org", "id_scheme": "registry_name", "id_value": norm,
                                          "name": name})
            last = objects._latest(conn, oid, "org.country")
            if not (last and last["method"] == "reviewed"):
                value = {"country": j["country"], "reason": j["reason"], "model": j["model"],
                         "country_method": j["country_method"], "needs_review": j["needs_review"],
                         "review_status": review_status(j), "via": "fda"}
                objects.append_claim(conn, {"subject_id": oid, "predicate": "org.country", "method": "model",
                                            "version_id": None, "quote": name, "value": value})
                pending += j["country"] in CN_CODES
            objects.append_claim(conn, {"subject_id": oid, "predicate": MARK, "method": "model", "version_id": None,
                                        "quote": name, "value": {"sources": sources.get(norm, [])}})
            written += 1
    return {"orgs_written": written, "china_pending": pending}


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
        result["not_in_sponsor_table"] = sum(not j["in_sponsor_table"] for j in judged.values())
        sources = {n: [k for k, v in (("fda_crl", "from_crl"), ("fda_recall", "from_recall")) if n in got[v]] for n in names}
        result.update(write_orgs(engine, names, judged, sources))
        result["unknown"] = sum(j["country"] == "unknown" for j in judged.values())
    if dry_run:
        with engine.connect() as conn:
            result["in_sponsor_table"] = conn.execute(
                text("SELECT count(*) FROM atlas_sponsors WHERE name_norm = ANY(:n)"), {"n": sorted(names)}).scalar_one()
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
