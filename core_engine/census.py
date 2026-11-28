"""
普查盘（M6，第二版）：从 fabric 底账全量翻一遍 ClinicalTrials 现行版本，按盘定义（ontology/census.json）筛出成员，存成快照。

  pull <盘号>    取一份快照：官方接口数 1 次总数（对账用）→ 翻 fabric 的 /api/fabric/records → 筛 → 一次事务写库。
  status <盘号>  打印最近一份快照的那一行 JSON。
表在 V020（atlas_census_pulls、atlas_census_members）。只读 fabric（GET），不建对象、不写说法、不送 WeKnora。
"""
import json
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
from loguru import logger
from sqlalchemy import text

from config.settings import APP
from core_engine.objects import normalize_name

CENSUS_FILE = Path(__file__).resolve().parents[1] / "ontology" / "census.json"
PAGE_LIMIT = 100
PAGE_RETRIES = 3
INSERT_BATCH = 1000
JSON_COLUMNS = ("phases", "collaborators", "conditions", "mesh_ids", "mesh_ancestors", "intervention_types",
                "interventions", "arm_drugs", "countries", "cn_states")
MEMBER_COLUMNS = ("nct", "title", "status", "phases", "first_posted", "last_update_posted", "primary_completion",
                  "primary_completion_type", "enrollment", "enrollment_type", "lead_sponsor", "lead_sponsor_norm",
                  "lead_class", "collaborators", "conditions", "mesh_ids", "mesh_ancestors", "intervention_types",
                  "interventions", "arm_drugs", "countries", "cn_states", "allocation")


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
        "allocation": (facts.get("design_info") or {}).get("allocation"),
    }


# ── 取数：fabric 和官方接口 ────────────────────────────────────────────
def iter_fabric_records(cutoff: str, client: httpx.Client | None = None, sleep=time.sleep):
    """顺序翻 fabric 的 /api/fabric/records（clinicaltrials 现行版本），逐条交出版本条目；一页失败重试 3 次。"""
    own = client is None
    client = client or httpx.Client(base_url=APP.FABRIC_API_URL, timeout=60,
                                    headers={"Authorization": f"Bearer {APP.FABRIC_READ_TOKEN}"})
    params = {"source_id": "clinicaltrials", "is_demo": "false", "mode": "current", "limit": PAGE_LIMIT,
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


# ── 命令行 ────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    """python -m core_engine.census pull|status <盘号>（经 scripts/atlas.sh run）。最后一行是 JSON。"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.census")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_ in (("pull", "取一份快照"), ("status", "打印最近一份快照的那一行")):
        sub.add_parser(name, help=help_).add_argument("census_id")
    args = parser.parse_args(argv)
    try:
        load_census(args.census_id)
    except KeyError:
        print(json.dumps({"error": "unknown_census", "census_id": args.census_id}))
        return 2
    if args.command == "status":
        latest = list_pulls(args.census_id, 1)
        print(json.dumps(latest[0] if latest else {"error": "no_pull"}, ensure_ascii=False))
        return 0 if latest else 1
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
