"""
普查盘（M6，第二版）：从 fabric 底账全量翻一遍 ClinicalTrials 现行版本，按盘定义（ontology/census.json）筛出成员，存成快照。

  pull <盘号>    取一份快照：官方接口数 1 次总数（对账用）→ 翻 fabric 的 /api/fabric/records → 筛 → 一次事务写库。
  status <盘号>  打印最近一份快照的那一行 JSON。
  sponsors <盘号>  重算申办方表 atlas_sponsors（M7）：判国家、数已知试验、标待复核。 review  人工复核（M7-R6）。
表在 V020（atlas_census_pulls、atlas_census_members）、V021（atlas_sponsors）。只读 fabric（GET），不建对象，不送 WeKnora。
"""
import csv
import json
import random
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
from loguru import logger
from sqlalchemy import text

from config.settings import APP
from core_engine.objects import LLM_WORKERS, ask_country, normalize_name

CENSUS_FILE = Path(__file__).resolve().parents[1] / "ontology" / "census.json"
PLACES_FILE = Path(__file__).resolve().parents[1] / "ontology" / "cn_places.json"
CN_CODES = ("CN", "HK", "MO")
COUNTRY_METHOD = "model"  # 模型只看名字判的国家（R1）；带试验点国家再问的记 model_sites（R10）
CN_SITE_COUNTRIES = {"China", "Hong Kong", "Macau"}
CACHE_TABLES = ("atlas_org_country_cache", "atlas_org_country_sites_cache")
ASK_CHUNK = 200  # 问模型每 200 个名写一次缓存，中途断了不白问
SAMPLE_SIZE = 100
PAGE_LIMIT = 100
PAGE_RETRIES = 3
INSERT_BATCH = 1000
JSON_COLUMNS = ("phases", "collaborators", "conditions", "mesh_ids", "mesh_ancestors", "intervention_types",
                "interventions", "arm_drugs", "countries", "cn_states", "cn_cities")
MEMBER_COLUMNS = ("nct", "title", "status", "phases", "first_posted", "last_update_posted", "primary_completion",
                  "primary_completion_type", "enrollment", "enrollment_type", "lead_sponsor", "lead_sponsor_norm",
                  "lead_class", "collaborators", "conditions", "mesh_ids", "mesh_ancestors", "intervention_types",
                  "interventions", "arm_drugs", "countries", "cn_states", "cn_cities", "allocation")


# ── 盘定义 ────────────────────────────────────────────────────────────
def load_census(census_id: str, path: Path = CENSUS_FILE) -> dict:
    """读 census.json，返回 {version, official, tolerance, id, query, filters}；盘号不存在抛 KeyError。"""
    doc = json.loads(path.read_text(encoding="utf-8"))
    spec = doc["censuses"][census_id]
    return {"id": census_id, "version": doc["version"], "official": doc["official"],
            "tolerance": doc["reconcile_tolerance"], "query": spec["query"], "filters": spec["filters"]}


# ── 筛选和转成员行（纯函数，不连库）─────────────────────────────────────
def _date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def in_census(item: dict, filters: dict) -> bool:
    """版本条目是否属于这个盘：干预性；干预类型含指定类型之一；首次公布日不早于起点；试验点国家含指定国家，或没有登记试验点。"""
    facts = item.get("facts") or {}
    if facts.get("study_type") != filters["study_type"]:
        return False
    types = {str((iv or {}).get("type") or "").upper() for iv in facts.get("interventions") or []}
    if not types & set(filters["intervention_types"]):
        return False
    posted = _date((item.get("source_published_at") or {}).get("value"))
    if posted is None or posted < date.fromisoformat(filters["first_posted_from"]):
        return False
    countries = {(loc or {}).get("country") for loc in facts.get("locations") or []} - {None, ""}
    if not countries:
        return bool(filters["allow_no_location"])
    return bool(countries & set(filters["countries"]))


def _dedup(values) -> list:
    return list(dict.fromkeys(values))


def _collaborators(item: dict) -> list[dict]:
    """raw_content 是登记库原件的 JSON 文本；解析不了或没有就是空列表。"""
    try:
        raw = json.loads(item.get("raw_content") or "")
        collabs = raw["protocolSection"]["sponsorCollaboratorsModule"].get("collaborators") or []
        return [{"name": c.get("name"), "class": c.get("class")} for c in collabs]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def _arm_drug(name: str) -> str:
    return name.split(":", 1)[1].strip() if ":" in name else name.strip()


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def member_from_item(item: dict) -> dict:
    """fabric 版本条目 → 一行成员（各列从版本哪里取，见 13 号卡 M6 第二版 R3）。"""
    facts = item.get("facts") or {}
    lead = facts.get("lead_sponsor") if isinstance(facts.get("lead_sponsor"), dict) else {}
    sponsor = lead.get("name")
    ivs = [iv or {} for iv in facts.get("interventions") or []]
    locs = [loc or {} for loc in facts.get("locations") or []]
    arm_names = [n for arm in facts.get("arm_groups") or [] if (arm or {}).get("type") == "EXPERIMENTAL"
                 for n in arm.get("interventionNames") or []]
    mesh = lambda key: [m.get("id") for m in facts.get(key) or [] if (m or {}).get("id")]  # noqa: E731
    published, updated = item.get("source_published_at") or {}, item.get("source_updated_at") or {}
    return {
        "nct": facts.get("trial_id") or item.get("source_record_id"),
        "title": item.get("title"), "status": facts.get("status"), "phases": facts.get("phase") or [],
        "first_posted": _date(published.get("value")), "last_update_posted": _date(updated.get("value")),
        "primary_completion": facts.get("primary_completion_date"),
        "primary_completion_type": facts.get("primary_completion_date_type"),
        "enrollment": _int(facts.get("enrollment")), "enrollment_type": facts.get("enrollment_type"),
        "lead_sponsor": sponsor, "lead_sponsor_norm": normalize_name(sponsor, org=True) if sponsor else None,
        "lead_class": lead.get("class"), "collaborators": _collaborators(item),
        "conditions": facts.get("conditions") or [], "mesh_ids": mesh("condition_mesh"),
        "mesh_ancestors": mesh("condition_mesh_ancestors"),
        "intervention_types": _dedup(iv["type"] for iv in ivs if iv.get("type")),
        "interventions": [iv["name"] for iv in ivs if iv.get("name")],
        "arm_drugs": _dedup(_arm_drug(n) for n in arm_names),
        "countries": sorted({loc["country"] for loc in locs if loc.get("country")}),
        "cn_states": sorted({loc["state"] for loc in locs if loc.get("country") == "China" and loc.get("state")}),
        "cn_cities": sorted({loc["city"] for loc in locs if loc.get("country") == "China" and loc.get("city")}),  # M32
        "allocation": (facts.get("design_info") or {}).get("allocation"),
    }


# ── 取数：fabric 和官方接口 ────────────────────────────────────────────
def iter_fabric_records(cutoff: str, client: httpx.Client | None = None, sleep=time.sleep, source_id: str = "clinicaltrials"):
    """顺序翻 fabric 的 /api/fabric/records（默认 clinicaltrials 现行版本；M45 传 cde_xxgk），逐条交出版本条目；一页失败重试 3 次。"""
    own = client is None
    client = client or httpx.Client(base_url=APP.FABRIC_API_URL, timeout=60,
                                    headers={"Authorization": f"Bearer {APP.FABRIC_READ_TOKEN}"})
    params = {"source_id": source_id, "is_demo": "false", "mode": "current", "limit": PAGE_LIMIT,
              "cutoff": cutoff}
    try:
        pages = 0
        while True:
            for attempt in range(1, PAGE_RETRIES + 1):
                try:
                    r = client.get("/api/fabric/records", params=params)
                    r.raise_for_status()
                    break
                except httpx.HTTPError as e:
                    if attempt == PAGE_RETRIES:
                        raise
                    logger.warning(f"[census] 第 {pages + 1} 页失败（{type(e).__name__}），重试 {attempt}")
                    sleep(2 * attempt)
            body = r.json()
            yield from body.get("items", [])
            pages += 1
            if pages % 200 == 0:
                logger.info(f"[census] 已翻 {pages} 页")
            if not body.get("next_cursor"):
                return
            params = {**params, "cursor": body["next_cursor"]}
    finally:
        if own:
            client.close()


def fetch_official_total(cfg: dict, client: httpx.Client | None = None, sleep=time.sleep) -> int | None:
    """官方接口按盘定义的查询式数总数（1 个请求，走代理、通用 User-Agent）；3 次都失败返回 None。"""
    off = cfg["official"]
    own = client is None
    client = client or httpx.Client(proxy=off["proxy"], timeout=off["timeout_seconds"],
                                    headers={"User-Agent": off["user_agent"]})
    try:
        for attempt in range(1, PAGE_RETRIES + 1):
            try:
                r = client.get(off["url"], params={"query.term": cfg["query"], "countTotal": "true", "pageSize": 1,
                                                   "fields": "NCTId"})
                r.raise_for_status()
                return int(r.json()["totalCount"])
            except (httpx.HTTPError, KeyError, ValueError) as e:
                logger.warning(f"[census] 官方总数取不到（{type(e).__name__}），第 {attempt} 次")
                if attempt < PAGE_RETRIES:
                    sleep(2 * attempt)
    finally:
        if own:
            client.close()
    return None


# ── 取一份快照 ─────────────────────────────────────────────────────────
def reconcile_ok(rows: int, total_reported: int | None, duplicates: int, tolerance: float) -> bool:
    """对账：官方总数取到了；nct 没有重复；有成员；条数和官方总数相差不超过 rows × 容差。"""
    return (total_reported is not None and duplicates == 0 and rows > 0
            and abs(rows - total_reported) <= rows * tolerance)


def _write_snapshot(engine, cfg: dict, started_at: datetime, total_reported, ok: bool, members: list[dict]) -> int:
    row = {"census_id": cfg["id"], "census_version": cfg["version"], "query": cfg["query"], "started_at": started_at,
           "total_reported": total_reported, "rows": len(members), "ok": ok}
    cols = ", ".join(MEMBER_COLUMNS)
    vals = ", ".join(f"CAST(:{c} AS jsonb)" if c in JSON_COLUMNS else f":{c}" for c in MEMBER_COLUMNS)
    with engine.begin() as conn:
        pull_id = conn.execute(text(
            "INSERT INTO atlas_census_pulls (census_id, census_version, query, started_at, finished_at, "
            "total_reported, rows, ok) VALUES (:census_id, :census_version, :query, :started_at, NOW(), "
            ":total_reported, :rows, :ok) RETURNING pull_id"), row).scalar()
        for i in range(0, len(members), INSERT_BATCH):
            batch = [{**{k: (json.dumps(m[k], ensure_ascii=False) if k in JSON_COLUMNS else m[k])
                         for k in MEMBER_COLUMNS}, "pull_id": pull_id} for m in members[i:i + INSERT_BATCH]]
            conn.execute(text(f"INSERT INTO atlas_census_members (pull_id, {cols}) VALUES (:pull_id, {vals})"), batch)
    return pull_id


def pull(census_id: str, engine=None, records=iter_fabric_records, official_total=fetch_official_total,
         path: Path = CENSUS_FILE) -> dict:
    """取一份快照，返回汇总。取数阶段出错（抛异常）什么都不写；写库在一个事务里。"""
    from db.session import get_engine

    cfg = load_census(census_id, path)
    started_at = datetime.now(timezone.utc)
    total_reported = official_total(cfg)
    members, scanned, duplicates = {}, 0, 0
    for item in records(started_at.isoformat()):
        scanned += 1
        if not in_census(item, cfg["filters"]):
            continue
        member = member_from_item(item)
        if member["nct"] in members:
            duplicates += 1
        else:
            members[member["nct"]] = member
    ok = reconcile_ok(len(members), total_reported, duplicates, cfg["tolerance"])
    pull_id = _write_snapshot(engine or get_engine(), cfg, started_at, total_reported, ok, list(members.values()))
    return {"census_id": census_id, "pull_id": pull_id, "rows": len(members), "total_reported": total_reported,
            "ok": ok, "fabric_scanned": scanned, "duplicates": duplicates}


# ── 读 ────────────────────────────────────────────────────────────────
def list_pulls(census_id: str | None = None, limit: int = 20, engine=None) -> list[dict]:
    """快照清单（不含成员），finished_at 倒序。"""
    from db.session import get_engine

    sql = ("SELECT pull_id, census_id, census_version, query, started_at, finished_at, total_reported, rows, ok "
           "FROM atlas_census_pulls WHERE (CAST(:c AS text) IS NULL OR census_id = :c) "
           "ORDER BY finished_at DESC NULLS LAST, pull_id DESC LIMIT :l")
    with (engine or get_engine()).connect() as conn:
        rows = conn.execute(text(sql), {"c": census_id, "l": max(1, min(limit, 100))}).mappings().all()
    return [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()} for r in rows]


# ── 申办方国家和复核（M7）─────────────────────────────────────────────
def load_places(path: Path = PLACES_FILE) -> dict:
    """读 ontology/cn_places.json，返回 {version, places}。"""
    doc = json.loads(path.read_text(encoding="utf-8"))
    return {"version": doc["version"], "places": doc["places"]}


def place_regex(places: list[str]) -> re.Pattern:
    """整词、不分大小写；长的地名排前面，同一位置取最长的。"""
    alts = "|".join(r"\s+".join(re.escape(w) for w in p.split()) for p in sorted(places, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alts})(?![A-Za-z0-9])", re.IGNORECASE)


def find_place(name: str, regex: re.Pattern) -> str | None:
    """名称里最靠前的中国地名，按名称里的写法返回；没有返回 None（M7-R3 第 4 条）。"""
    m = regex.search(name or "")
    return m.group(0) if m else None


def sponsor_stats(trials: dict[str, list]) -> tuple[int, int, int]:
    """trials：登记号 → 试验点国家列表。返回 (known_trials, site_trials, cn_site_trials)（M7-R3、R4）。"""
    sited = [c for c in trials.values() if c]
    return len(trials), len(sited), sum(1 for c in sited if set(c) & CN_SITE_COUNTRIES)


def needs_review_flag(country: str, site_trials: int, cn_site_trials: int, exempt_place: str | None,
                      lead_class: str | None = None) -> bool:
    """M7-R9：满足下面任一条就为真（有复核结论的名由写库那一步置假）。
    1. R3 原规则：国家是 CN/HK/MO；有登记试验点的已知试验；它们都没有中国试验点；名称不含中国地名；
    2. 国家是 CN/HK/MO；类别 INDUSTRY；一个登记了试验点的试验都没有；名称不含中国地名；
    3. 国家是 CN/HK/MO/unknown 以外的（含 TW），名称含中国地名；
    4. 国家 unknown，类别 INDUSTRY。"""
    if country in CN_CODES:
        return exempt_place is None and ((site_trials > 0 and cn_site_trials == 0)
                                         or (lead_class == "INDUSTRY" and site_trials == 0))
    if country == "unknown":
        return lead_class == "INDUSTRY"
    return exempt_place is not None


def is_china_sponsor(country: str, needs_review: bool, reviewed_country: str | None = None) -> bool:
    """M7-R5 口径：有复核结论以 reviewed_country 为准；否则国家在 CN/HK/MO 且 needs_review 为假。"""
    if reviewed_country:
        return reviewed_country in CN_CODES
    return country in CN_CODES and not needs_review


def build_sponsors(members: list[dict], atlas_trials: list[dict], atlas_orgs: list[dict]) -> dict[str, dict]:
    """规范化名 → {name, lead_class, trials}（M7-R1 的名单、R3 的"已知试验"）。
    members：快照成员 {nct, name, norm, lead_class, countries}；atlas_trials：Atlas 的试验对象 {nct, name(申办方名), norm,
    countries}（countries 是 trial.site_countries 的最新值，没有这条说法是 None）；atlas_orgs：Atlas 的 org 对象 {name, norm}。
    已知试验 ＝ 快照里它主申办的 ＋ Atlas 里它主申办的，按登记号去重；两边都有时，Atlas 有试验点说法的以 Atlas 为准。
    name 取快照里出现最多的写法（并列取字典序小的），只在 Atlas 里的取 Atlas 的名；lead_class 取快照里出现最多的。"""
    book: dict[str, dict] = {}
    names: dict[str, Counter] = {}
    classes: dict[str, Counter] = {}
    for m in members:
        book.setdefault(m["norm"], {"trials": {}})["trials"][m["nct"]] = list(m["countries"] or [])
        names.setdefault(m["norm"], Counter())[m["name"]] += 1
        if m.get("lead_class"):
            classes.setdefault(m["norm"], Counter())[m["lead_class"]] += 1
    for t in atlas_trials:
        trials = book.setdefault(t["norm"], {"trials": {}})["trials"]
        if t["countries"] is not None or t["nct"] not in trials:
            trials[t["nct"]] = list(t["countries"] or [])
        if t["name"]:
            names.setdefault(t["norm"], Counter())[t["name"]] += 0
    for o in atlas_orgs:
        book.setdefault(o["norm"], {"trials": {}})
        if o["name"]:
            names.setdefault(o["norm"], Counter())[o["name"]] += 0
    for norm, entry in book.items():
        pick = lambda c: sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]  # noqa: E731
        entry["name"] = pick(names[norm]) if names.get(norm) else norm
        entry["lead_class"] = pick(classes[norm]) if classes.get(norm) else None
    return book


def _org_norm(row) -> str:
    """org 对象的规范化名：registry_name 的 id_value 就是；别的编号方案按名称规范化。"""
    return row.id_value if row.id_scheme == "registry_name" else normalize_name(row.name, org=True)


def _latest_ok_pull(conn, census_id: str) -> int | None:
    return conn.execute(text("SELECT pull_id FROM atlas_census_pulls WHERE census_id = :c AND ok "
                             "ORDER BY finished_at DESC, pull_id DESC LIMIT 1"), {"c": census_id}).scalar()


def _read_inputs(conn, pull_id: int):
    # M53：全球试验（atlas_global_trials 里不在普查盘的）不算 M7 的"已知试验"，免得全球申办方被送去问模型；表还没建（V030 前）就不过滤
    has_global = conn.execute(text("SELECT to_regclass('atlas_global_trials') IS NOT NULL")).scalar()
    not_global_only = ("NOT EXISTS (SELECT 1 FROM atlas_global_trials g WHERE g.nct = substr(sp.subject_id, 11) "
                       "AND NOT g.in_census)") if has_global else "TRUE"
    members = [{"nct": r.nct, "name": r.lead_sponsor, "norm": r.lead_sponsor_norm, "lead_class": r.lead_class,
                "countries": r.countries} for r in conn.execute(text(
                    "SELECT nct, lead_sponsor, lead_sponsor_norm, lead_class, countries FROM atlas_census_members "
                    "WHERE pull_id = :p AND lead_sponsor_norm IS NOT NULL AND lead_sponsor_norm <> '' LIMIT 200000"),
                {"p": pull_id})]
    atlas_trials = [{"nct": r.subject_id.split(":", 2)[2], "name": r.name, "norm": _org_norm(r),
                     "countries": r.site_countries} for r in conn.execute(text(
                         "WITH sp AS (SELECT DISTINCT ON (subject_id) subject_id, value->>'object_id' AS org_id "
                         "  FROM atlas_claims WHERE predicate = 'trial.sponsor' ORDER BY subject_id, claim_id DESC), "
                         "sc AS (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims "
                         "  WHERE predicate = 'trial.site_countries' ORDER BY subject_id, claim_id DESC) "
                         "SELECT sp.subject_id, o.id_scheme, o.id_value, o.name, sc.value AS site_countries "
                         "FROM sp JOIN atlas_objects o ON o.object_id = sp.org_id AND o.kind = 'org' "
                         "LEFT JOIN sc ON sc.subject_id = sp.subject_id "
                         "WHERE " + not_global_only + " LIMIT 200000"))]
    atlas_orgs = [{"name": r.name, "norm": _org_norm(r)} for r in conn.execute(text(
        # M53：只取"有过 org.country 说法"的（Atlas 自己按名问过国家的）；全球试验写的国家说法（value.via = global）不算，
        # 全球申办方不进申办方表
        "SELECT id_scheme, id_value, name FROM atlas_objects o WHERE kind = 'org' AND EXISTS "
        "(SELECT 1 FROM atlas_claims c WHERE c.subject_id = o.object_id AND c.predicate = 'org.country' "
        "AND COALESCE(c.value->>'via', '') <> 'global') LIMIT 200000"))]
    return members, [t for t in atlas_trials if t["norm"]], [o for o in atlas_orgs if o["norm"]]


def _ask_failed(answer: dict) -> bool:
    """ask_country 把"调用失败"和"答不出"都记 unknown；失败时没有理由，这种不写缓存，下次重问。"""
    return answer["country"] == "unknown" and not answer["reason"]


def resolve_countries(engine, names: dict[str, str], ask=None, table: str = "atlas_org_country_cache",
                      hints: dict[str, list] | None = None) -> tuple[dict[str, dict], dict]:
    """M7-R1：规范化名 → 缓存里的国家；缓存没有的问模型一次（最多 LLM_WORKERS 个并发），结果写回缓存。
    names：规范化名 → 要问的名称。返回 (缓存里查到或新问到的, {asked, failed, seconds})。
    table：只看名字的缓存是 atlas_org_country_cache（R1）；带试验点国家再问的缓存是 atlas_org_country_sites_cache（R10，V028），
    hints：规范化名 → 给模型的试验点国家（R1 不给，传空）。"""
    assert table in CACHE_TABLES
    ask = ask or ask_country
    hints = hints or {}
    norms = sorted(names)
    cached: dict[str, dict] = {}
    with engine.connect() as conn:
        for i in range(0, len(norms), 2000):
            cached.update({r.name_norm: dict(r._mapping) for r in conn.execute(text(
                f"SELECT name_norm, country, reason, model FROM {table} WHERE name_norm = ANY(:n)"),
                {"n": norms[i:i + 2000]})})
    todo = [n for n in norms if n not in cached]
    started, failed = time.time(), 0

    def one(norm):
        try:
            return ask(names[norm], hints.get(norm, []))
        except Exception as e:  # 一次调用出错不拖垮整批：记失败，下次重问
            logger.warning(f"[census] 问模型出错（{type(e).__name__}）")
            return {"country": "unknown", "reason": "", "model": ""}

    for i in range(0, len(todo), ASK_CHUNK):
        chunk = todo[i:i + ASK_CHUNK]
        with ThreadPoolExecutor(LLM_WORKERS) as pool:
            answers = list(pool.map(one, chunk))
        good = {n: a for n, a in zip(chunk, answers) if not _ask_failed(a)}
        failed += len(chunk) - len(good)
        with engine.begin() as conn:
            for n, a in good.items():
                conn.execute(text(f"INSERT INTO {table} (name_norm, country, reason, model) "
                                  "VALUES (:n, :country, :reason, :model) ON CONFLICT (name_norm) DO NOTHING"),
                             {"n": n, **a})
        cached.update({n: {"name_norm": n, **a} for n, a in good.items()})
        logger.info(f"[census] 已问模型 {min(i + ASK_CHUNK, len(todo))}/{len(todo)}，失败 {failed}")
    return cached, {"asked": len(todo), "failed": failed, "seconds": round(time.time() - started, 1)}


def judge_sponsor_countries(engine, names: dict[str, str], ask=None,
                            lead_classes: dict[str, str | None] | None = None) -> tuple[dict[str, dict], dict]:
    """判一批申办方名的国家，普查重算（sponsors）和 objects.sync_trials 共用这一段，判申办方国家只有这一条路。
    names：规范化名 → 名称。问模型只看名字、不给试验点国家（M7-R1），查缓存、写缓存也在 resolve_countries 里。
    返回 ({规范化名: {country, reason, model, country_method, needs_review}}, {asked, failed, seconds})：
    - 名字在申办方表里：国家、判定方式、要复核都取表里的结论（有复核结论用复核国家，方式记 reviewed，不再要复核）；
    - 名字不在申办方表里（普查盘外的新申办方，没有试验统计）：国家取模型答案，方式记 model；判成 CN/HK/MO 的一律要复核，
      复核前不算中国（M7-R5 口径：表里没有它，读试验接口时国家是空、按非中国算）；别的国家按 needs_review_flag 的名称和类别条款。
    调用失败的名没有答案，国家记 unknown，不写缓存（下次再问）。"""
    answers, stats = resolve_countries(engine, names, ask)
    norms = sorted(names)
    table: dict[str, object] = {}
    with engine.connect() as conn:
        for i in range(0, len(norms), 2000):
            table.update({r.name_norm: r for r in conn.execute(text(
                "SELECT name_norm, country, country_method, needs_review, reviewed_country, reviewed_at "
                "FROM atlas_sponsors WHERE name_norm = ANY(:n)"), {"n": norms[i:i + 2000]})})
    regex = place_regex(load_places()["places"])
    classes = lead_classes or {}
    out = {}
    for norm in norms:
        a = answers.get(norm) or {"country": "unknown", "reason": "", "model": ""}
        row = table.get(norm)
        if row is not None and row.reviewed_at is not None:
            country, method, review = row.reviewed_country or row.country, "reviewed", False
        elif row is not None:
            country, method, review = row.country, row.country_method, bool(row.needs_review)
        else:
            country, method = a["country"], COUNTRY_METHOD
            review = True if country in CN_CODES else needs_review_flag(
                country, 0, 0, find_place(names[norm], regex), classes.get(norm))
        out[norm] = {"country": country, "reason": a["reason"], "model": a["model"], "country_method": method,
                     "needs_review": review, "in_sponsor_table": row is not None}
    return out, stats


def _write_sponsors(engine, rows: list[dict], pull_id: int):
    """整表一个事务：upsert 每个名（reviewed 三栏不动；有复核结论的 needs_review 一直为假），
    再删掉这次没有的名（有复核结论的留着）。新插入的行 first_pull_id 记这一盘（R11）；已有的行不改它。"""
    cols = ("name_norm", "name", "lead_class", "country", "country_method", "needs_review", "exempt_place",
            "known_trials", "site_trials", "cn_site_trials", "first_pull_id")
    rows = [{**r, "first_pull_id": pull_id} for r in rows]
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols[1:] if c not in ("needs_review", "first_pull_id"))
    sql = (f"INSERT INTO atlas_sponsors ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)}) "
           f"ON CONFLICT (name_norm) DO UPDATE SET {sets}, needs_review = CASE WHEN atlas_sponsors.reviewed_at "
           f"IS NOT NULL THEN FALSE ELSE EXCLUDED.needs_review END")
    with engine.begin() as conn:
        for i in range(0, len(rows), INSERT_BATCH):
            conn.execute(text(sql), rows[i:i + INSERT_BATCH])
        conn.execute(text("DELETE FROM atlas_sponsors WHERE reviewed_at IS NULL AND name_norm <> ALL(:n)"),
                     {"n": [r["name_norm"] for r in rows]})


def write_sample(engine, pull_id: int, out_dir: Path = Path("/data/tmp")) -> tuple[Path, int]:
    """M7-R8、R11：out_dir/sponsor-sample-<pull_id>.csv，没有复核结论的名里分三组：
    needs_review（全部待复核的）、sample（随机 100 个判为 CN/HK/MO 且没待复核的）、
    new_foreign（这一盘新出现、INDUSTRY、cn_site_trials>0、没被判为 CN/HK/MO 的全部名）。
    一个名同时符合 needs_review 和 new_foreign 时两组各出现一行。多一列 is_new（first_pull_id 等于这一盘）。"""
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT s.name_norm, s.name, s.country, s.lead_class, s.known_trials, s.site_trials, s.cn_site_trials, "
            "s.needs_review, s.exempt_place, s.first_pull_id = :p AS is_new, COALESCE(x.reason, c.reason) AS reason "
            "FROM atlas_sponsors s LEFT JOIN atlas_org_country_cache c USING (name_norm) "
            "LEFT JOIN atlas_org_country_sites_cache x ON x.name_norm = s.name_norm AND s.country_method = 'model_sites' "
            "WHERE s.reviewed_at IS NULL ORDER BY s.name_norm LIMIT 100000"), {"p": pull_id})]
    for r in rows:
        r["is_new"] = bool(r["is_new"])
    review_rows = [r for r in rows if r["needs_review"]]
    rest = [r for r in rows if r["country"] in CN_CODES and not r["needs_review"]]
    picked = sorted(random.Random(pull_id).sample(rest, min(SAMPLE_SIZE, len(rest))), key=lambda r: r["name_norm"])
    new_foreign = [r for r in rows if r["is_new"] and r["lead_class"] == "INDUSTRY" and r["cn_site_trials"] > 0
                   and r["country"] not in CN_CODES]
    path = out_dir / f"sponsor-sample-{pull_id}.csv"
    fields = ["group", "name", "country", "lead_class", "known_trials", "site_trials", "cn_site_trials",
              "needs_review", "exempt_place", "is_new", "reason"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for group, part in (("needs_review", review_rows), ("sample", picked), ("new_foreign", new_foreign)):
            for r in part:
                w.writerow({**r, "group": group})
    return path, len(review_rows) + len(picked) + len(new_foreign)


def _recompute_regions(engine, census_id: str, out_dir: Path) -> dict:
    """M32：申办方重算的最后一步，重算属地。这一步出错不让申办方重算失败，但在输出里写明（regions.error）。"""
    try:
        from core_engine import regions

        return regions.recompute(engine, census_id, out_dir=out_dir)
    except Exception as e:  # 不带令牌、连接串，只写错误类型
        logger.error(f"[census] 属地重算失败：{type(e).__name__}")
        return {"error": type(e).__name__}


def sponsors(census_id: str, engine=None, ask=None, out_dir: Path = Path("/data/tmp")) -> dict:
    """重算申办方表（M7-R1、R3、R4、R8）：最近一份 ok 快照的主申办方 ＋ Atlas 的 org 对象，按规范化名去重；
    判国家（缓存→模型）；数已知试验；按复核规则标 needs_review；整表一个事务写；最后写抽样表。"""
    from db.session import get_engine

    engine = engine or get_engine()
    started = time.time()
    with engine.connect() as conn:
        pull_id = _latest_ok_pull(conn, census_id)
        if pull_id is None:
            raise LookupError("no_ok_pull")
        members, atlas_trials, atlas_orgs = _read_inputs(conn, pull_id)
    book = build_sponsors(members, atlas_trials, atlas_orgs)
    answers, asked = resolve_countries(engine, {n: e["name"] for n, e in book.items()}, ask)
    regex = place_regex(load_places()["places"])
    rows = []
    for norm, e in book.items():
        country = (answers.get(norm) or {}).get("country", "unknown")
        known, site, cn_site = sponsor_stats(e["trials"])
        rows.append({"name_norm": norm, "name": e["name"], "lead_class": e["lead_class"], "country": country,
                     "country_method": COUNTRY_METHOD, "exempt_place": find_place(e["name"], regex),
                     "known_trials": known, "site_trials": site, "cn_site_trials": cn_site, "_trials": e["trials"]})
    # M7-R10：判为 unknown、类别不是 INDUSTRY、有中国试验点、没有复核结论的名，带试验点国家再问一次
    with engine.connect() as conn:
        reviewed = {r.name_norm for r in conn.execute(text(
            "SELECT name_norm FROM atlas_sponsors WHERE reviewed_at IS NOT NULL LIMIT 100000"))}
    # 类别为空的名不知道是不是企业，按企业对待，不走这条（11-30 裁定）
    again = [r for r in rows if r["country"] == "unknown" and r["lead_class"] not in (None, "", "INDUSTRY")
             and r["cn_site_trials"] > 0 and r["name_norm"] not in reviewed]
    site_answers, asked_sites = resolve_countries(
        engine, {r["name_norm"]: r["name"] for r in again}, ask, table="atlas_org_country_sites_cache",
        hints={r["name_norm"]: sorted({c for cs in r["_trials"].values() for c in cs}) for r in again})
    for r in again:
        a = site_answers.get(r["name_norm"])
        if a:  # 答的还是不知道也记 model_sites；调用失败的没有答案，保持原样，下次重问
            r["country"], r["country_method"] = a["country"], "model_sites"
    for r in rows:
        r["needs_review"] = needs_review_flag(r["country"], r["site_trials"], r["cn_site_trials"], r["exempt_place"],
                                              r["lead_class"])
        del r["_trials"]
    _write_sponsors(engine, rows, pull_id)
    sample, sample_rows = write_sample(engine, pull_id, out_dir)
    regions_out = _recompute_regions(engine, census_id, out_dir)
    return {"census_id": census_id, "pull_id": pull_id, "sponsors": len(rows), "asked_model": asked["asked"],
            "model_failed": asked["failed"], "model_seconds": asked["seconds"],
            "asked_sites": asked_sites["asked"], "sites_failed": asked_sites["failed"],
            "sites_seconds": asked_sites["seconds"],
            "china": sum(r["country"] in CN_CODES for r in rows),
            # needs_review＝表里实际为真的个数；reviewed_not_flagged＝按规则该标、但已有复核结论所以不标的个数
            "needs_review": sum(r["needs_review"] and r["name_norm"] not in reviewed for r in rows),
            "reviewed_not_flagged": sum(r["needs_review"] and r["name_norm"] in reviewed for r in rows),
            "sample": str(sample), "sample_rows": sample_rows, "regions": regions_out,
            "seconds": round(time.time() - started, 1)}


def review(name: str, country: str, evidence: str, by: str, engine=None) -> dict:
    """M7-R6 人工复核：写 reviewed 三栏、review_kind 记 human（M68）、needs_review 置假；对应的 org 对象存在就追加一条 org.country 说法
    （method=reviewed，带复核人 by）。by 必填：谁核的。"""
    if not (by or "").strip():
        raise ValueError("by_required")
    by = by.strip()
    from core_engine.objects import append_claim
    from db.session import get_engine

    norm, country = normalize_name(name, org=True), country.upper()
    with (engine or get_engine()).begin() as conn:
        found = conn.execute(text("UPDATE atlas_sponsors SET reviewed_country = :c, reviewed_evidence = :e, "
                                  "reviewed_at = NOW(), review_kind = 'human', needs_review = FALSE WHERE name_norm = :n RETURNING name"),
                             {"c": country, "e": evidence, "n": norm}).first()
        if not found:
            raise LookupError("no_such_sponsor")
        org_id = f"org:registry_name:{norm}"
        has_org = bool(conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id = :o AND kind = 'org'"),
                                    {"o": org_id}).first())
        if has_org:
            append_claim(conn, {"subject_id": org_id, "predicate": "org.country", "method": "reviewed",
                                "value": {"country": country, "by": by}, "version_id": None, "quote": evidence})
    return {"name_norm": norm, "name": found[0], "reviewed_country": country, "org_claim": has_org}


def list_sponsors(country: str | None = None, needs_review: bool | None = None, engine=None) -> list[dict]:
    """申办方表（M7-R7）。country 按口径里的国家筛：有复核结论的用 reviewed_country，否则用 country。"""
    from db.session import get_engine

    sql = ("SELECT name_norm, name, lead_class, country, country_method, needs_review, exempt_place, known_trials, "
           "site_trials, cn_site_trials, reviewed_country, reviewed_evidence, reviewed_at, review_kind FROM atlas_sponsors "
           "WHERE (CAST(:c AS text) IS NULL OR COALESCE(reviewed_country, country) = :c) "
           "AND (CAST(:r AS boolean) IS NULL OR needs_review = :r) ORDER BY name_norm LIMIT 50000")
    with (engine or get_engine()).connect() as conn:
        rows = conn.execute(text(sql), {"c": country.upper() if country else None, "r": needs_review}).mappings().all()
    return [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()} for r in rows]


# ── 命令行 ────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    """python -m core_engine.census pull|status|sponsors <盘号>；review --name --country --evidence --by（经 scripts/atlas.sh run）。
    最后一行是 JSON。"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.census")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_ in (("pull", "取一份快照"), ("status", "打印最近一份快照的那一行"),
                        ("sponsors", "重算申办方表（M7）")):
        sub.add_parser(name, help=help_).add_argument("census_id")
    rv = sub.add_parser("review", help="人工复核一个申办方的国家（M7-R6）")
    rv.add_argument("--name", required=True)
    rv.add_argument("--country", required=True, help="两位国家代码，如 CN、US")
    rv.add_argument("--evidence", required=True, help="出处")
    rv.add_argument("--by", required=True, help="谁核的（人名）")
    args = parser.parse_args(argv)
    if args.command == "review":
        country, evidence = args.country.strip().upper(), args.evidence.strip()
        if not re.fullmatch(r"[A-Z]{2}", country) or not evidence or not args.by.strip():
            print(json.dumps({"error": "invalid_args", "detail": "country 要两位字母，evidence、by 不能空"}, ensure_ascii=False))
            return 2
        try:
            print(json.dumps(review(args.name, country, evidence, args.by), ensure_ascii=False))
            return 0
        except LookupError:
            print(json.dumps({"error": "no_such_sponsor", "name": args.name}, ensure_ascii=False))
            return 1
    try:
        load_census(args.census_id)
    except KeyError:
        print(json.dumps({"error": "unknown_census", "census_id": args.census_id}))
        return 2
    if args.command == "status":
        latest = list_pulls(args.census_id, 1)
        print(json.dumps(latest[0] if latest else {"error": "no_pull"}, ensure_ascii=False))
        return 0 if latest else 1
    if args.command == "sponsors":
        try:
            result = sponsors(args.census_id)
        except LookupError:
            print(json.dumps({"error": "no_ok_pull", "census_id": args.census_id}))
            return 1
        except Exception as e:  # 不带令牌、连接串，只打印错误类型
            logger.error(f"[census] 重算申办方失败：{type(e).__name__}")
            print(json.dumps({"error": "sponsors_failed", "kind": type(e).__name__}))
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 1 if result["model_failed"] or result["sites_failed"] else 0  # 有问失败的名：表已写，再跑一次补
    try:
        result = pull(args.census_id)
    except Exception as e:  # 取数或写库出错：不带令牌、连接串，只打印错误类型
        logger.error(f"[census] 取数失败：{type(e).__name__}")
        print(json.dumps({"error": "pull_failed", "kind": type(e).__name__}))
        return 1
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
