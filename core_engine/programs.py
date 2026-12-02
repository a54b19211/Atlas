"""药 × 适应症"疑似首个三期"（M11）。

给一个含三期的试验，对它的每个（试验组药，适应症 MeSH 号）组合，用官方接口数"此前已公布的三期有几个"。至少一个组合是 0，
就记"疑似首个三期"。只叫"疑似"：查法写在说法里（trial.first_phase3），同一个试验 30 天内不重查。

    GET /api/objects/trials/{nct}/first-phase3                       （api/routers/objects.py，只读：first_phase3_cached）
    python -m core_engine.programs first-phase3 [NCT ...] [--all-phase3] [--limit N] [--force]   （补数：联网、留底）

查询不联网、不写库（12-02）：接口只读 30 天内已有的说法，没有就答"覆盖不全"并说缺什么；联网问官方接口、追加说法
（first_phase3_of）只由上面的补数命令显式触发。

阈值在 ontology/programs.json（G2）；官方接口的地址、代理、User-Agent 读 ontology/census.json 的 official 一段。
"""
import argparse
import json
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from loguru import logger
from sqlalchemy import text

from core_engine import census, objects

PROGRAMS_FILE = Path(__file__).resolve().parents[1] / "ontology" / "programs.json"
BEIJING = timezone(timedelta(hours=8))
PREDICATE = "trial.first_phase3"


class NoSuchTrial(Exception):
    """Atlas 里没有这个试验对象。"""


class OfficialUnreachable(Exception):
    """官方接口重试几次仍然取不到。"""


def load_rules(path: Path = PROGRAMS_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _official() -> dict:
    return json.loads(census.CENSUS_FILE.read_text(encoding="utf-8"))["official"]


# ── 查询式（M11-R2）─────────────────────────────────────────────────────
def drug_query(object_id: str, name: str) -> str:
    """查官方接口用的药名。研发代号药用名称里的原写法（保留连字符，HMPL-306）；通用名药用清洗后的名。"""
    _, scheme, value = object_id.split(":", 2)
    if scheme == "dev_code":
        for code, fragment in objects.find_dev_codes(name):
            if code == value:
                return fragment
    return value


def query_term(mesh: str, first_posted: date, phase: str = "PHASE3") -> str:
    """此前三期的查询式：同一个 MeSH 号、首次公布日在本试验首次公布日的前一天及以前。"""
    before = (first_posted - timedelta(days=1)).isoformat()
    return f"AREA[Phase]{phase} AND AREA[ConditionMeshId]{mesh} AND AREA[StudyFirstPostDate]RANGE[MIN,{before}]"


# ── 官方接口：全进程共用一把锁，两次请求至少隔 interval_seconds ──────────────
_RATE = threading.Lock()
_LAST = [0.0]


def official_count(intr: str, term: str, *, rules: dict | None = None, client: httpx.Client | None = None,
                   sleep=time.sleep, clock=time.monotonic) -> int:
    rules, off = rules or load_rules(), _official()
    own = client is None
    client = client or httpx.Client(proxy=off["proxy"], timeout=off["timeout_seconds"],
                                    headers={"User-Agent": off["user_agent"]})
    params = {"query.intr": intr, "query.term": term, "countTotal": "true", "pageSize": 1,
              "fields": rules["count_fields"]}
    try:
        with _RATE:
            for attempt in range(1, rules["retries"] + 1):
                wait = _LAST[0] + rules["interval_seconds"] - clock()
                if wait > 0:
                    sleep(wait)
                try:
                    r = client.get(off["url"], params=params)
                    _LAST[0] = clock()
                    r.raise_for_status()
                    return int(r.json()["totalCount"])
                except (httpx.HTTPError, KeyError, ValueError) as e:
                    _LAST[0] = clock()
                    logger.warning(f"[programs] 官方接口取不到（{type(e).__name__}），第 {attempt} 次")
                    if attempt < rules["retries"]:
                        sleep(rules["retry_wait_seconds"] * attempt)
    finally:
        if own:
            client.close()
    raise OfficialUnreachable(intr)


# ── 一个试验 ─────────────────────────────────────────────────────────────
def _beijing_day(now: datetime) -> date:
    return now.astimezone(BEIJING).date()


def _state(conn, oid: str) -> dict | None:
    """试验的现有说法（每个谓词最新一条）；Atlas 里没有这个试验返回 None。"""
    if not conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id=:o AND kind='trial'"), {"o": oid}).first():
        return None
    return {p: objects._latest(conn, oid, p) for p in
            ("trial.phase", "trial.first_posted", "trial.test_drugs", "trial.conditions", PREDICATE)}


def _combos(drugs: list[dict], conditions: list[dict]) -> list[dict]:
    """药 × MeSH 号，按（药对象编号，MeSH 号）排序；药名查询式一样的药只算一个。"""
    seen, out = set(), []
    meshes = sorted((c["object_id"].rsplit(":", 1)[-1], c.get("term") or "") for c in conditions)
    for d in sorted(drugs, key=lambda d: d["object_id"]):
        q = drug_query(d["object_id"], d.get("name") or "")
        for mesh, term in meshes:
            if (q, mesh) not in seen:
                seen.add((q, mesh))
                out.append({"drug": d["object_id"], "drug_name": d.get("name") or "", "drug_query": q,
                            "mesh": mesh, "term": term})
    return out


def _base_value(state: dict, rules: dict) -> dict:
    drugs = (state["trial.test_drugs"] or {}).get("value") or {}
    return {"applicable": True, "suspected_first": False, "no_mesh": False, "no_drug": False,
            "no_first_posted": False, "arm_unknown": bool(drugs.get("arm_unknown")), "truncated": False,
            "first_posted": (state["trial.first_posted"] or {}).get("value"), "checks": [],
            "rules_version": rules["version"]}


def _check(state: dict, rules: dict, count, now: datetime) -> dict:
    """R2–R4：缺 MeSH 号、药或首次公布日的试验记标记、不查；否则逐个组合问官方接口。
    任何一次取不到就整个抛出，不留半个结论。"""
    value = _base_value(state, rules)
    drugs = ((state["trial.test_drugs"] or {}).get("value") or {}).get("drugs") or []
    conditions = [c for c in (state["trial.conditions"] or {}).get("value") or [] if c.get("object_id")]  # 没对上词表的（unmatched）不查
    posted = None
    try:
        posted = date.fromisoformat(str(value["first_posted"])[:10])
    except ValueError:
        value["no_first_posted"] = True
    value["no_mesh"], value["no_drug"] = not conditions, not drugs
    if value["no_mesh"] or value["no_drug"] or value["no_first_posted"]:
        return value
    combos = _combos(drugs, conditions)
    if len(combos) > rules["max_combos"]:
        combos, value["truncated"] = combos[:rules["max_combos"]], True
    for c in combos:
        term = query_term(c["mesh"], posted, rules["phase"])
        prior = int(count(c["drug_query"], term))
        value["checks"].append({**c, "prior_count": prior, "query": term,
                                "checked_at": now.astimezone(BEIJING).isoformat(timespec="seconds")})
    value["suspected_first"] = any(c["prior_count"] == 0 for c in value["checks"])
    return value


def _quote(value: dict) -> str:
    return "\n".join(f"query.intr={c['drug_query']}; query.term={c['query']}" for c in value["checks"])


def _cached(state: dict, rules: dict, today: date) -> dict | None:
    latest = state[PREDICATE]
    if latest and latest.get("source_date") and (today - latest["source_date"]).days <= rules["cache_days"]:
        return latest["value"]
    return None


FILL_COMMAND = "scripts/atlas.sh run core_engine.programs first-phase3 {nct}"


def first_phase3_cached(nct: str, *, engine=None, now: datetime | None = None, rules: dict | None = None) -> dict:
    """查询用，纯只读：不联网、不写库、不加锁，只在只读事务里读试验现有的说法。
    status 用《09》的四态：不含三期或 30 天内有说法为"正常"；含三期而 30 天内没有说法为"覆盖不全"，missing 说缺什么、
    fill 给补数命令（不在这里取）。Atlas 里没有这个试验抛 NoSuchTrial。"""
    from db.session import get_engine

    engine, rules = engine or get_engine(), rules or load_rules()
    now = now or datetime.now(timezone.utc)
    nct = nct.strip().upper()
    oid = objects.object_id("trial", "nct", nct)
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        try:
            state = _state(conn, oid)
        finally:
            conn.rollback()
    if state is None:
        raise NoSuchTrial(nct)
    if rules["phase"] not in ((state["trial.phase"] or {}).get("value") or []):
        return {"nct": nct, "status": "正常", "applicable": False, "suspected_first": False, "checks": []}
    hit = _cached(state, rules, _beijing_day(now))
    if hit is not None:
        return {"nct": nct, **hit, "cached": True, "status": "正常"}
    last = (state[PREDICATE] or {}).get("source_date")
    when = f"上次查是 {last.isoformat()}，已超过 {rules['cache_days']} 天" if last else "从没查过"
    return {"nct": nct, "status": "覆盖不全", "applicable": True, "suspected_first": None, "cached": False, "checks": [],
            "last_checked": last.isoformat() if last else None,
            "missing": f"这个含三期的试验近 {rules['cache_days']} 天内没有'此前已公布的三期有几个'的官方登记库计数（{when}）；"
                       "查询不联网、不写库，所以没有现查，不能说是不是首个三期。",
            "fill": FILL_COMMAND.format(nct=nct)}


def first_phase3_of(nct: str, *, engine=None, count=None, now: datetime | None = None, force: bool = False,
                    rules: dict | None = None) -> dict:
    """M11-R1 到 R6。不含三期：不查不留底；含三期：30 天内有说法就返回它，否则现查、留底。
    会联网、会写库：只给补数命令（run_batch）用，查询接口用 first_phase3_cached。
    Atlas 里没有这个试验抛 NoSuchTrial；官方接口取不到抛 OfficialUnreachable（什么都不写）。"""
    from db.session import get_engine

    engine, rules = engine or get_engine(), rules or load_rules()
    now = now or datetime.now(timezone.utc)
    nct = nct.strip().upper()
    oid = objects.object_id("trial", "nct", nct)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as lock:
        lock.execute(text("SELECT pg_advisory_lock(hashtext(:k))"), {"k": oid})  # 同一个试验同时来两个请求：后到的等
        try:
            with engine.begin() as conn:
                state = _state(conn, oid)
            if state is None:
                raise NoSuchTrial(nct)
            if rules["phase"] not in ((state["trial.phase"] or {}).get("value") or []):
                return {"nct": nct, "applicable": False, "suspected_first": False, "checks": []}
            hit = None if force else _cached(state, rules, _beijing_day(now))
            if hit is not None:
                return {"nct": nct, **hit, "cached": True}
            value = _check(state, rules, count or official_count, now)
            with engine.begin() as conn:
                objects.append_claim(conn, {"subject_id": oid, "predicate": PREDICATE, "value": value,
                                            "method": "registry", "version_id": None, "quote": _quote(value),
                                            "source_date": _beijing_day(now).isoformat()})
            return {"nct": nct, **value, "cached": False}
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": oid})


# ── 命令行 ───────────────────────────────────────────────────────────────
def phase3_ncts(engine, limit: int | None) -> list[str]:
    """Atlas 里最新 trial.phase 含 PHASE3 的试验登记号，按登记号排序；一条有上限的查询。"""
    sql = ("SELECT substr(subject_id, 11) FROM (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims "
           "WHERE predicate='trial.phase' ORDER BY subject_id, claim_id DESC) t "
           "WHERE value @> '[\"PHASE3\"]'::jsonb ORDER BY 1 LIMIT :n")
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '30s'"))
        return [r[0] for r in conn.execute(text(sql), {"n": limit or 100000})]


def run_batch(ncts: list[str], *, engine, count=None, now=None, force=False, rules=None) -> dict:
    """逐个算；一个失败记 failed 继续，连续 stop_after_failures 个失败就停（官方接口多半挂了）。"""
    rules = rules or load_rules()
    base = count or official_count
    requests = [0]

    def counted(intr, term):
        requests[0] += 1
        return base(intr, term)

    out = dict.fromkeys(("trials", "applicable", "cached", "checked", "no_mesh", "suspected_first", "not_first",
                         "failed"), 0)
    started, streak, stopped = time.monotonic(), 0, False
    for nct in ncts:
        if streak >= rules["stop_after_failures"]:
            stopped = True
            break
        out["trials"] += 1
        try:
            r = first_phase3_of(nct, engine=engine, count=counted, now=now, force=force, rules=rules)
            streak = 0
        except (OfficialUnreachable, NoSuchTrial) as e:
            out["failed"] += 1
            streak += 1
            logger.warning(f"[programs] {nct} 失败：{type(e).__name__}")
            continue
        if not r["applicable"]:
            continue
        out["applicable"] += 1
        out["cached"] += bool(r.get("cached"))
        out["checked"] += not r.get("cached")
        out["no_mesh"] += bool(r.get("no_mesh"))
        out["suspected_first"] += bool(r["suspected_first"])
        out["not_first"] += not r["suspected_first"]
    return {**out, "requests": requests[0], "stopped_early": stopped, "seconds": round(time.monotonic() - started, 1)}


def main(argv=None) -> int:
    from db.session import get_engine

    parser = argparse.ArgumentParser(prog="python -m core_engine.programs")
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("first-phase3", help="算含三期的试验的'疑似首个三期'，留底")
    cmd.add_argument("ncts", nargs="*", metavar="NCT")
    cmd.add_argument("--all-phase3", action="store_true", help="Atlas 里全部含 PHASE3 的试验")
    cmd.add_argument("--limit", type=int, help="只取前 N 个（和 --all-phase3 一起用）")
    cmd.add_argument("--force", action="store_true", help="30 天内的也重查")
    args = parser.parse_args(argv)
    if not (args.ncts or args.all_phase3):
        print(json.dumps({"error": "refused: give NCT numbers or --all-phase3"}))
        return 2
    bad = [n for n in args.ncts if not re.fullmatch(r"NCT\d{8}", n.strip().upper())]
    if bad:
        print(json.dumps({"error": "invalid_nct", "ncts": bad}))
        return 2
    engine = get_engine()
    ncts = [n.strip().upper() for n in args.ncts] + (phase3_ncts(engine, args.limit) if args.all_phase3 else [])
    result = run_batch(list(dict.fromkeys(ncts)), engine=engine, force=args.force)
    print(json.dumps(result))
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
