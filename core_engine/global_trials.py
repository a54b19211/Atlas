"""
全球药物试验进对象册（M53）：把 fabric 底账里 ClinicalTrials 现行版本中的干预性药物试验，都建成试验对象，带"试的药、治的病、申办方"。
表在 V030（atlas_global_runs 运行记录、atlas_global_trials 暂存和记账）。对象和说法写进已有的 atlas_objects、atlas_claims。

  scan --full --confirm-quiet [--resume]   读 fabric 全量 → 筛范围 → 摘要存暂存表（这一遍同时数出试验数，R1）
  apply [--redo]                           暂存 → 对象和说法（不读 fabric）；标"在不在普查盘里"；打印汇总（R7）
  update --confirm-quiet                   每周增量（R6）：从水位往后读 /changes → 暂存 → apply
  status                                   只打印汇总和最近几次运行

读 fabric 只走本机读接口（不直连库），单连接、页间隔、页数/条数/时长上限、禁读标记文件，见 ontology/global_trials.json。
申办方国家只有一条判法（census.judge_sponsor_countries，和普查重算、同步试验同一段）：普查盘外的申办方也问模型（只看名字），
说法标"模型判定未复核"；判成 CN/HK/MO 而申办方表里没有它的，标"需复核"，复核前不算中国。
不改普查盘（atlas_census_*）和申办方表（atlas_sponsors）；表里已有的申办方不复制成说法。
"""
import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from loguru import logger
from sqlalchemy import text

from config.settings import APP
from core_engine import census, objects

CONFIG_FILE = Path(__file__).resolve().parents[1] / "ontology" / "global_trials.json"
NCT = re.compile(r"NCT\d{8}")
DROP_PREDICATES = {"trial.studies", "trial.site_countries"}  # M53 不写：对照药在内的全部干预、试验点国家
EXIT_NO_CONFIRM, EXIT_HOLD = 2, 3


class Refused(RuntimeError):
    def __init__(self, code: int, reason: str):
        super().__init__(reason)
        self.code, self.reason = code, reason


def load_config(path: Path = CONFIG_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ── 范围和摘要（纯函数）────────────────────────────────────────────────
def classify(item: dict, cfg: dict) -> str:
    """范围判断：返回 'in' 或不在范围的原因 not_interventional / no_drug_type / bad_nct。
    R1（11-30 裁定）：干预性，且至少一个干预类型是 DRUG、BIOLOGICAL、GENETIC；不限国家、阶段、年份。"""
    facts = item.get("facts") or {}
    if facts.get("study_type") != cfg["scope"]["study_type"]:
        return "not_interventional"
    types = {str((iv or {}).get("type") or "").upper() for iv in facts.get("interventions") or []}
    if not types & set(cfg["scope"]["intervention_types"]):
        return "no_drug_type"
    nct = str(facts.get("trial_id") or item.get("source_record_id") or "").strip().upper()
    return "in" if NCT.fullmatch(nct) else "bad_nct"


def extract_of(item: dict) -> dict:
    """只摘 objects.trial_plan 要用的几项；形状同 fabric 版本条目，可以直接交给 trial_plan。"""
    f = item.get("facts") or {}
    keys = ("trial_id", "official_title", "phase", "status", "lead_sponsor", "interventions", "arm_groups",
            "condition_mesh", "condition_mesh_ancestors", "conditions")
    return {"source_id": "clinicaltrials", "version_id": item["version_id"], "source_record_id": item.get("source_record_id"),
            "title": item.get("title"), "source_published_at": item.get("source_published_at"),
            "source_updated_at": item.get("source_updated_at"), "facts": {k: f.get(k) for k in keys if k in f}}


def _keep_unmatched_conditions(claims: list[dict], facts: dict):
    """12-02 裁定：对不上 MeSH 词表的病名，登记原话原样留一条 {"term": 原话, "unmatched": True}（不给 object_id，不建病对象）。
    产品 12-02 再定：只给"一个标准词都没对上"（condition_mesh 为空）的试验留原话；对上任何一个词条的试验不加（原话在资料库原件里）。同一句原话只留一条。"""
    cl = next((c for c in claims if c["predicate"] == "trial.conditions"), None)
    if cl is None:
        return
    value = list(cl["value"] or [])
    if value:
        return
    seen = set()
    for raw in facts.get("conditions") or []:
        t = str(raw or "").strip()
        if t and t.casefold() not in seen:
            seen.add(t.casefold())
            value.append({"term": t, "unmatched": True})
    cl["value"] = value


def global_plan(extract: dict) -> dict | None:
    """一个暂存条目 → {nct, version_id, objects, claims}。用 M10 的 trial_plan，再去掉 M53 不写的，加两条新说法。
    不写 trial.studies、trial.site_countries；对照药不建对象。org.country 由 apply 在判国家之后追加（只给申办方表外的）。"""
    plan = objects.trial_plan(extract)
    if not plan:
        return None
    claims = [c for c in plan["claims"] if c["predicate"] not in DROP_PREDICATES]
    base = {"subject_id": plan["trial"]["object_id"], "method": "registry", "version_id": plan["version_id"],
            "source_date": claims[0].get("source_date") if claims else None}
    facts = extract.get("facts") or {}
    lead = facts.get("lead_sponsor") if isinstance(facts.get("lead_sponsor"), dict) else {}
    if plan["org"] and lead.get("class"):
        claims.append({**base, "predicate": "trial.sponsor_class", "value": {"class": lead["class"]}, "quote": lead["class"]})
    anc = [{"id": str(m["id"]), "term": str(m.get("term") or "")} for m in facts.get("condition_mesh_ancestors") or []
           if (m or {}).get("id")]
    claims.append({**base, "predicate": "trial.condition_ancestors", "value": anc, "quote": "; ".join(a["id"] for a in anc)})
    _keep_unmatched_conditions(claims, facts)
    objs = [o for o in [plan["trial"], plan["org"], *plan["extra"]] if o]
    return {"nct": plan["nct"], "version_id": plan["version_id"], "objects": objs, "claims": claims, "org": plan["org"],
            "lead_class": plan.get("lead_class")}


# ── 闸和取数 ──────────────────────────────────────────────────────────
def hold_active(cfg: dict) -> bool:
    return Path(cfg["quiet_hold_file"]).exists()


def gate(cfg: dict, confirm: bool):
    """读 fabric 之前的闸：没明说确认退出 2；禁读标记文件在退出 3。两种情况都不发任何请求。"""
    if not confirm:
        raise Refused(EXIT_NO_CONFIRM, "需要 --confirm-quiet（读 fabric 要确认不在 M42、M43 写库的时段）")
    if hold_active(cfg):
        raise Refused(EXIT_HOLD, f"禁读标记文件在：{cfg['quiet_hold_file']}")


def make_fetcher(cfg: dict, sleep=time.sleep):
    """默认的取页函数 fetch(path, params) -> dict：单连接、60 秒超时、失败重试 3 次（间隔 2、4 秒）。"""
    client = httpx.Client(base_url=APP.FABRIC_API_URL, timeout=cfg["page_timeout_seconds"],
                          headers={"Authorization": f"Bearer {APP.FABRIC_READ_TOKEN}"})

    def fetch(path: str, params: dict) -> dict:
        for attempt in range(1, cfg["page_retries"] + 1):
            try:
                r = client.get(path, params=params)
                r.raise_for_status()
                return r.json()
            except httpx.HTTPError as e:
                if attempt == cfg["page_retries"]:
                    raise
                logger.warning(f"[global] 取页失败（{type(e).__name__}），重试 {attempt}")
                sleep(2 * attempt)

    fetch.close = client.close
    return fetch


# ── 暂存 ──────────────────────────────────────────────────────────────
def _new_counters() -> dict:
    return {"out_of_scope": {"not_interventional": 0, "no_drug_type": 0, "bad_nct": 0}, "combination_only": 0,
            "by_type": {}, "empty_test_drugs": 0, "no_mesh": 0, "stage_new": 0, "stage_changed": 0}


def _count_item(counters: dict, item: dict, reason: str):
    facts = item.get("facts") or {}
    types = {str((iv or {}).get("type") or "").upper() for iv in facts.get("interventions") or []}
    if reason != "in":
        counters["out_of_scope"][reason] += 1
        if reason == "no_drug_type" and "COMBINATION_PRODUCT" in types:
            counters["combination_only"] += 1  # 只含组合产品（没有药物类三种）的试验：不进范围，数出来看少了多少
        return
    for t in types:
        counters["by_type"][t] = counters["by_type"].get(t, 0) + 1
    if not objects.test_drugs_of(facts)[0]:
        counters["empty_test_drugs"] += 1
    if not facts.get("condition_mesh"):
        counters["no_mesh"] += 1


def stage_rows(engine, rows: list[dict], counters: dict):
    """upsert 进暂存表；版本号没变的不动。一个事务。"""
    if not rows:
        return
    with engine.begin() as conn:
        existing = {r.nct: r.version_id for r in conn.execute(
            text("SELECT nct, version_id FROM atlas_global_trials WHERE nct = ANY(:n)"), {"n": [r["nct"] for r in rows]})}
        todo = [r for r in rows if existing.get(r["nct"]) != r["version_id"]]
        for r in todo:
            counters["stage_changed" if r["nct"] in existing else "stage_new"] += 1
        if todo:
            conn.execute(text(
                "INSERT INTO atlas_global_trials (nct, version_id, published_seq, extract) "
                "VALUES (:nct, :version_id, :seq, CAST(:extract AS jsonb)) ON CONFLICT (nct) DO UPDATE SET "
                "version_id = EXCLUDED.version_id, published_seq = EXCLUDED.published_seq, extract = EXCLUDED.extract, "
                "updated_at = NOW()"),
                [{"nct": r["nct"], "version_id": r["version_id"], "seq": r["seq"],
                  "extract": json.dumps(r["extract"], ensure_ascii=False)} for r in todo])


def _row_of(item: dict) -> dict:
    facts = item.get("facts") or {}
    nct = str(facts.get("trial_id") or item.get("source_record_id")).strip().upper()
    return {"nct": nct, "version_id": item["version_id"], "seq": item.get("published_seq"), "extract": extract_of(item)}


def _save_run(engine, run_id: int, **cols):
    sets = ", ".join(f"{k} = CAST(:{k} AS jsonb)" if k == "counters" else f"{k} = :{k}" for k in cols)
    vals = {**cols, "id": run_id}
    if "counters" in vals:
        vals["counters"] = json.dumps(vals["counters"], ensure_ascii=False)
    with engine.begin() as conn:
        conn.execute(text(f"UPDATE atlas_global_runs SET {sets} WHERE run_id = :id"), vals)


def _scan_report(run: dict) -> dict:
    c = run["counters"]
    return {"mode": run["mode"], "run_id": run["run_id"], "state": run["state"], "stop_reason": run.get("stop_reason"),
            "pages": run["pages"], "scanned": run["scanned"], "in_scope": run["in_scope"],
            "out_of_scope": c["out_of_scope"], "by_type": c["by_type"], "combination_only": c["combination_only"],
            "empty_test_drugs": c["empty_test_drugs"], "no_mesh": c["no_mesh"],
            "stage_new": c["stage_new"], "stage_changed": c["stage_changed"],
            "seq_from": run["seq_from"], "seq_to": run["seq_to"], "seconds": run.get("seconds")}


def scan_full(engine, cfg: dict | None = None, confirm: bool = False, resume: bool = False, fetch=None, ask=None,
              sleep=time.sleep, now=time.time) -> dict:
    """全量读（R1、R2）。fetch(path, params) 可替换（测试用替身）。"""
    cfg = cfg or load_config()
    gate(cfg, confirm)
    with engine.begin() as conn:
        busy = conn.execute(text("SELECT run_id FROM atlas_global_runs WHERE mode='full' AND state='running' LIMIT 1")).first()
        prev = conn.execute(text("SELECT * FROM atlas_global_runs WHERE mode='full' AND state IN ('stopped','failed') "
                                 "ORDER BY run_id DESC LIMIT 1")).mappings().first() if resume else None
        if busy:
            raise Refused(EXIT_NO_CONFIRM, f"已有一个全量在跑（run {busy.run_id}）；崩了的先把它改成 failed 再 --resume")
        if resume and not prev:
            raise Refused(EXIT_NO_CONFIRM, "没有可接着读的全量（stopped 或 failed）")
        if prev:
            run_id = prev["run_id"]
            conn.execute(text("UPDATE atlas_global_runs SET state='running', stop_reason=NULL WHERE run_id=:i"), {"i": run_id})
            run = dict(prev)
            run["counters"] = {**_new_counters(), **(prev["counters"] or {})}
        else:
            cutoff = datetime.now(timezone.utc)
            run_id = conn.execute(text("INSERT INTO atlas_global_runs (mode, cutoff, state) VALUES ('full', :c, 'running') "
                                       "RETURNING run_id"), {"c": cutoff}).scalar()
            run = {"run_id": run_id, "mode": "full", "cutoff": cutoff, "seq_from": 0, "seq_to": None, "cursor": None,
                   "pages": 0, "scanned": 0, "in_scope": 0, "counters": _new_counters()}
    fetch = fetch or make_fetcher(cfg, sleep)
    lim, started = cfg["full"], now()
    params = {"source_id": cfg["source_id"], "is_demo": "false", "mode": "current", "limit": cfg["page_limit"],
              "cutoff": run["cutoff"].isoformat()}
    if run["cursor"]:
        params["cursor"] = run["cursor"]
    state, reason, buffer, pages_this = "failed", None, [], 0
    try:
        while True:
            if pages_this >= lim["max_pages"]:
                state, reason = "stopped", "max_pages"
            elif run["scanned"] >= lim["max_items"]:
                state, reason = "stopped", "max_items"
            elif now() - started >= lim["max_seconds"]:
                state, reason = "stopped", "max_seconds"
            elif pages_this % cfg["hold_check_every_pages"] == 0 and hold_active(cfg):
                state, reason = "stopped", "hold_file"
            if reason:
                break
            body = fetch("/api/fabric/records", params)
            if run["seq_to"] is None:
                run["seq_to"] = (body.get("coverage") or {}).get("max_seq")
            for item in body.get("items", []):
                run["scanned"] += 1
                why = classify(item, cfg)
                _count_item(run["counters"], item, why)
                if why == "in":
                    run["in_scope"] += 1
                    buffer.append(_row_of(item))
            run["pages"] += 1
            pages_this += 1
            run["cursor"] = body.get("next_cursor")
            if len(buffer) >= cfg["stage_batch"] or not run["cursor"]:
                stage_rows(engine, buffer, run["counters"])
                buffer = []
                _save_run(engine, run_id, pages=run["pages"], scanned=run["scanned"], in_scope=run["in_scope"],
                          cursor=run["cursor"], seq_to=run["seq_to"], counters=run["counters"])
            if not run["cursor"]:
                state = "staged"
                break
            params = {**params, "cursor": run["cursor"]}
            sleep(cfg["page_interval_seconds"])
    except Exception as e:  # noqa: BLE001 - 记下来再抛
        reason = f"error: {type(e).__name__}"
        raise
    finally:
        if buffer:
            stage_rows(engine, buffer, run["counters"])  # 当前页已经读完、游标已前进，暂存不能丢
        _save_run(engine, run_id, state=state, stop_reason=reason, finished_at=datetime.now(timezone.utc),
                  pages=run["pages"], scanned=run["scanned"], in_scope=run["in_scope"], cursor=run["cursor"],
                  seq_to=run["seq_to"], counters=run["counters"])
        if hasattr(fetch, "close"):
            fetch.close()
    run.update(state=state, stop_reason=reason, seconds=round(now() - started, 1))
    return _scan_report(run)


def update(engine, cfg: dict | None = None, confirm: bool = False, fetch=None, sleep=time.sleep, now=time.time, ask=None) -> dict:
    """每周增量（R6）：从水位往后读 /changes，范围内的暂存，再 apply。水位是发布序号，读到哪记到哪，停了下次接着读不漏。"""
    cfg = cfg or load_config()
    gate(cfg, confirm)
    with engine.begin() as conn:
        last = conn.execute(text(
            "SELECT * FROM atlas_global_runs WHERE (mode='full' AND state='staged') OR (mode='incr' AND state IN ('staged','stopped')) "
            "ORDER BY run_id DESC LIMIT 1")).mappings().first()
        if not last or last["seq_to"] is None:
            raise Refused(EXIT_NO_CONFIRM, "还没有读完的全量（没有水位）：先 scan --full")
        newer_full = conn.execute(text("SELECT 1 FROM atlas_global_runs WHERE mode='full' AND state IN ('stopped','failed','running') "
                                       "AND run_id > :i LIMIT 1"), {"i": last["run_id"]}).first()
        if newer_full:
            raise Refused(EXIT_NO_CONFIRM, "有一个没读完的全量：先 scan --full --resume")
        after = last["seq_to"]
        run_id = conn.execute(text("INSERT INTO atlas_global_runs (mode, seq_from, seq_to, state) VALUES ('incr', :a, :a, 'running') "
                                   "RETURNING run_id"), {"a": after}).scalar()
    fetch = fetch or make_fetcher(cfg, sleep)
    lim, started = cfg["incr"], now()
    run = {"run_id": run_id, "mode": "incr", "seq_from": after, "seq_to": after, "pages": 0, "scanned": 0, "in_scope": 0,
           "counters": _new_counters()}
    state, reason = "failed", None
    try:
        while True:
            if run["pages"] >= lim["max_pages"]:
                state, reason = "stopped", "max_pages"
            elif run["scanned"] >= lim["max_items"]:
                state, reason = "stopped", "max_items"
            elif now() - started >= lim["max_seconds"]:
                state, reason = "stopped", "max_seconds"
            elif run["pages"] % cfg["hold_check_every_pages"] == 0 and hold_active(cfg):
                state, reason = "stopped", "hold_file"
            if reason:
                break
            body = fetch("/api/fabric/changes", {"source_id": cfg["source_id"], "is_demo": "false", "after": after,
                                                  "limit": cfg["page_limit"]})
            items = sorted(body.get("items", []), key=lambda i: i.get("published_seq") or 0)
            latest: dict[str, dict] = {}
            for item in items:
                run["scanned"] += 1
                why = classify(item, cfg)
                _count_item(run["counters"], item, why)
                if why == "in":
                    run["in_scope"] += 1
                    row = _row_of(item)
                    latest[row["nct"]] = row  # 同一批里同一个试验取序号最大的
            stage_rows(engine, list(latest.values()), run["counters"])
            run["pages"] += 1
            after = run["seq_to"] = body.get("next_after", after)
            _save_run(engine, run_id, pages=run["pages"], scanned=run["scanned"], in_scope=run["in_scope"],
                      seq_to=run["seq_to"], counters=run["counters"])
            if len(items) < cfg["page_limit"]:
                state = "staged"
                break
            sleep(cfg["page_interval_seconds"])
    except Exception as e:  # noqa: BLE001
        reason = f"error: {type(e).__name__}"
        raise
    finally:
        _save_run(engine, run_id, state=state, stop_reason=reason, finished_at=datetime.now(timezone.utc),
                  pages=run["pages"], scanned=run["scanned"], in_scope=run["in_scope"], seq_to=run["seq_to"],
                  counters=run["counters"])
        if hasattr(fetch, "close"):
            fetch.close()
    run.update(state=state, stop_reason=reason, seconds=round(now() - started, 1))
    report = _scan_report(run)
    report["apply"] = apply(engine, cfg, ask=ask)
    report["changed"], report["new"] = run["counters"]["stage_changed"], run["counters"]["stage_new"]
    return report


# ── 写对象和说法 ──────────────────────────────────────────────────────
def _latest_many(conn, subjects: list[str], predicates: list[str]) -> dict:
    rows = conn.execute(text(
        "SELECT DISTINCT ON (subject_id, predicate) subject_id, predicate, value, method, source_date FROM atlas_claims "
        "WHERE subject_id = ANY(:s) AND predicate = ANY(:p) ORDER BY subject_id, predicate, claim_id DESC"),
        {"s": subjects, "p": predicates}).mappings()
    return {(r["subject_id"], r["predicate"]): dict(r) for r in rows}


def apply_batch(conn, plans: list[dict]) -> int:
    """一批计划写进对象和说法；说法只在和最新一条不同时追加（objects.same_claim）。返回追加条数。"""
    objs = {}
    for p in plans:
        for o in p["objects"]:
            objs.setdefault(o["object_id"], o)
    if objs:
        conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) "
                          "VALUES (:object_id, :kind, :id_scheme, :id_value, :name) ON CONFLICT (object_id) DO NOTHING"),
                     list(objs.values()))
    claims = [c for p in plans for c in p["claims"]]
    latest = _latest_many(conn, sorted({c["subject_id"] for c in claims}), sorted({c["predicate"] for c in claims}))
    fresh = [c for c in claims if not objects.same_claim(latest.get((c["subject_id"], c["predicate"])), c)]
    if fresh:
        conn.execute(text(
            "INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote, event_date, source_date) "
            "VALUES (:subject_id, :predicate, CAST(:value AS jsonb), :method, :version_id, :quote, "
            "CAST(:event_date AS date), CAST(:source_date AS date))"),
            [{"event_date": None, "source_date": None, **c, "value": json.dumps(c["value"], ensure_ascii=False)} for c in fresh])
    return len(fresh)


def mark_census(engine, census_id: str = "cn_drug_trials") -> dict:
    """在不在普查盘里：看是不是最新一份 ok 普查盘的成员（不另算筛选条件）。只改 atlas_global_trials。"""
    with engine.begin() as conn:
        pull = census._latest_ok_pull(conn, census_id)
        if pull is None:
            conn.execute(text("UPDATE atlas_global_trials SET in_census = FALSE, census_pull_id = NULL WHERE in_census"))
            return {"census_pull_id": None, "census_missing": 0}
        conn.execute(text("UPDATE atlas_global_trials g SET in_census = FALSE, census_pull_id = :p WHERE g.in_census AND NOT EXISTS "
                          "(SELECT 1 FROM atlas_census_members m WHERE m.pull_id = :p AND m.nct = g.nct)"), {"p": pull})
        conn.execute(text("UPDATE atlas_global_trials g SET in_census = TRUE, census_pull_id = :p FROM atlas_census_members m "
                          "WHERE m.pull_id = :p AND m.nct = g.nct AND (NOT g.in_census OR g.census_pull_id IS DISTINCT FROM :p)"),
                     {"p": pull})
        missing = conn.execute(text("SELECT count(*) FROM atlas_census_members m WHERE m.pull_id = :p AND NOT EXISTS "
                                    "(SELECT 1 FROM atlas_global_trials g WHERE g.nct = m.nct)"), {"p": pull}).scalar()
    return {"census_pull_id": pull, "census_missing": missing}


def review_status(judged: dict) -> str:
    """M53-R5（11-30 裁定）：已有复核结论 → 已复核；判成中国而申办方表里没有它（或本来就标了要复核）→ 需复核；其余 → 模型判定未复核。"""
    if judged["country_method"] == "reviewed":
        return "已复核"
    return "需复核" if judged["needs_review"] else "模型判定未复核"


def country_claims(engine, plans: list[dict], ask=None) -> dict:
    """判这一批申办方的国家（普查盘外的才写说法）。判法只有 census.judge_sponsor_countries 这一条，只看名字、不给试验点国家。
    返回 {org object_id: 说法}；申办方表里已有的名不写（国家从申办方表取，不复制成说法）。在写库事务之外调用，免得问模型时占着事务。"""
    names, classes = {}, {}
    for p in plans:
        if p.get("org"):
            names.setdefault(p["org"]["id_value"], p["org"]["name"])
            classes.setdefault(p["org"]["id_value"], p.get("lead_class"))
    if not names:
        return {}
    judged, _ = census.judge_sponsor_countries(engine, names, ask, classes)
    out = {}
    for p in plans:
        o = p.get("org")
        j = judged.get(o["id_value"]) if o else None
        if j is None or j["in_sponsor_table"]:
            continue
        out[o["object_id"]] = {"subject_id": o["object_id"], "predicate": "org.country", "method": "model",
                               "value": {"country": j["country"], "reason": j["reason"], "model": j["model"],
                                         "country_method": j["country_method"], "needs_review": j["needs_review"],
                                         "review_status": review_status(j), "via": "global"},
                               "version_id": p["version_id"], "quote": o["name"]}
    return out


def apply(engine, cfg: dict | None = None, redo: bool = False, ask=None, countries: bool = True,
          max_batches: int = 0) -> dict:
    """暂存 → 对象和说法。可中断可接着做（按 nct 翻页）；不读 fabric。
    申办方国家：普查盘外的申办方问模型（缓存里有的不再问），追加 org.country 说法（标 review_status、via=global）。
    countries=False（命令行 --no-country）：只写试验对象和它们的说法，不问模型、不写 org.country——
    12-02 产品按 M68 定：模型判的国别只出候选、等人核，改好之前写对象册先不带国别。
    max_batches>0：写满这么多批就停（先写一小批核一遍用）。"""
    cfg = cfg or load_config()
    last, done, added, skipped, batches = "", 0, 0, 0, 0
    while True:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT nct, version_id, extract FROM atlas_global_trials WHERE nct > :last "
                "AND (:redo OR applied_version IS DISTINCT FROM version_id) ORDER BY nct LIMIT :n"),
                {"last": last, "redo": redo, "n": cfg["apply_batch"]}).mappings().all()
        if not rows:
            break
        plans = []
        for r in rows:
            plan = global_plan(r["extract"])
            if plan:
                plans.append(plan)
            else:
                skipped += 1
        by_org = country_claims(engine, plans, ask) if countries else {}
        for p in plans:
            c = by_org.get(p["org"]["object_id"]) if p.get("org") else None
            if c:
                p["claims"].append(c)
        with engine.begin() as conn:
            added += apply_batch(conn, plans)
            conn.execute(text("UPDATE atlas_global_trials SET applied_version = version_id WHERE nct = ANY(:n)"),
                         {"n": [r["nct"] for r in rows]})
        done += len(rows)
        last = rows[-1]["nct"]
        batches += 1
        if max_batches and batches >= max_batches:
            break
    out = {"applied": done, "claims_added": added, "skipped": skipped}
    out.update(mark_census(engine))
    out.update(summary(engine, cfg))
    return out


# ── 汇总（R7）和读 ────────────────────────────────────────────────────
def summary(engine, cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    with engine.begin() as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{int(cfg['sql_timeout_seconds'])}s'"))
        latest = ("WITH latest AS (SELECT DISTINCT ON (c.subject_id) c.value FROM atlas_claims c "
                  "JOIN atlas_global_trials g ON c.subject_id = 'trial:nct:' || g.nct WHERE c.predicate = :p "
                  "ORDER BY c.subject_id, c.claim_id DESC) ")
        drugs = conn.execute(text(latest + "SELECT count(DISTINCT d->>'object_id') FROM latest, "
                                  "jsonb_array_elements(latest.value->'drugs') d"), {"p": "trial.test_drugs"}).scalar()
        sponsors = conn.execute(text(latest + "SELECT count(DISTINCT value->>'object_id') FROM latest"),
                                {"p": "trial.sponsor"}).scalar()
        row = conn.execute(text("SELECT count(*) AS n, count(*) FILTER (WHERE in_census) AS c, "
                                "count(*) FILTER (WHERE applied_version IS DISTINCT FROM version_id) AS pending "
                                "FROM atlas_global_trials")).one()
        members = conn.execute(text(
            "SELECT count(*) FROM atlas_census_members WHERE pull_id = (SELECT pull_id FROM atlas_census_pulls "
            "WHERE census_id = 'cn_drug_trials' AND ok ORDER BY finished_at DESC, pull_id DESC LIMIT 1)")).scalar()
        sp = conn.execute(text("SELECT count(*) FROM atlas_sponsors")).scalar()
    return {"trials": row.n, "distinct_test_drugs": drugs, "sponsors": sponsors, "in_census": row.c,
            "census_members": members, "pending_apply": row.pending, "atlas_sponsors_rows": sp}


def recent_runs(engine, limit: int = 5) -> list[dict]:
    with engine.begin() as conn:
        rows = conn.execute(text("SELECT run_id, mode, state, stop_reason, pages, scanned, in_scope, seq_from, seq_to, started_at, "
                                 "finished_at FROM atlas_global_runs ORDER BY run_id DESC LIMIT :n"), {"n": limit}).mappings()
        return [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()} for r in rows]


def get_global_trial(nct: str, engine=None) -> dict | None:
    """单个全球试验：官方栏目的几条说法 ＋ 类别、上级、在不在普查盘、申办方国家。
    国家：在申办方表里的，按 7.0 第 17 条（有复核国家用复核，否则模型判的，调 census.is_china_sponsor）；
    不在表里读 apply 写的 org.country 说法（标"模型判定未复核"或"需复核"，需复核的不算中国）；没有说法才是"未判"。"""
    from db.session import get_engine

    nct = nct.strip().upper()
    oid = objects.object_id("trial", "nct", nct)
    with (engine or get_engine()).begin() as conn:
        g = conn.execute(text("SELECT in_census, census_pull_id, version_id FROM atlas_global_trials WHERE nct = :n"),
                         {"n": nct}).first()
        if not g:
            return None
        claims = objects._claims(conn, [oid])
        cur = lambda p: (objects._current(claims, p) or {}).get("value")  # noqa: E731
        sponsor = cur("trial.sponsor")
        country = {"country": None, "status": "未判"}
        if sponsor:
            row = conn.execute(text("SELECT s.country, s.needs_review, s.reviewed_country, s.review_kind FROM atlas_objects o "
                                    "JOIN atlas_sponsors s ON s.name_norm = o.id_value WHERE o.object_id = :o"),
                               {"o": sponsor["object_id"]}).first()
            if row:
                country = {"country": row.reviewed_country or row.country,
                           "status": (("网上查的、待人核" if row.review_kind == "web_search" else "模型判定、待人核") if row.reviewed_country and row.review_kind in ("web_search", "model")
                              else "已复核" if row.reviewed_country else "模型判定"),
                           "is_china": census.is_china_sponsor(row.country, row.needs_review, row.reviewed_country)}
            else:  # 申办方表外：读 apply 写的 org.country 说法；需复核的不算中国
                oc = (objects._current(objects._claims(conn, [sponsor["object_id"]]), "org.country") or {}).get("value")
                if oc:
                    country = {"country": oc["country"], "status": oc.get("review_status", "模型判定未复核"),
                               "is_china": census.is_china_sponsor(oc["country"], bool(oc.get("needs_review")))}
    return {"nct": nct, "object_id": oid, "in_census": g.in_census, "census_pull_id": g.census_pull_id, "version_id": g.version_id,
            "phase": cur("trial.phase"), "status": cur("trial.status"), "first_posted": cur("trial.first_posted"),
            "sponsor": sponsor, "sponsor_class": (cur("trial.sponsor_class") or {}).get("class"), "sponsor_country": country,
            "test_drugs": (cur("trial.test_drugs") or {}).get("drugs", []), "conditions": cur("trial.conditions") or [],
            "condition_ancestors": cur("trial.condition_ancestors") or []}


# ── 命令入口 ──────────────────────────────────────────────────────────
def main(argv=None) -> int:
    from db.session import get_engine

    ap = argparse.ArgumentParser(prog="core_engine.global_trials")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--full", action="store_true", required=True)
    s.add_argument("--confirm-quiet", action="store_true")
    s.add_argument("--resume", action="store_true")
    a = sub.add_parser("apply")
    a.add_argument("--redo", action="store_true")
    a.add_argument("--no-country", action="store_true",
                   help="只写试验对象，不问模型判申办方国别（M68：模型判的国别只出候选）")
    a.add_argument("--max-batches", type=int, default=0, help="写满 N 批就停（先写一小批核一遍用）")
    u = sub.add_parser("update")
    u.add_argument("--confirm-quiet", action="store_true")
    sub.add_parser("status")
    args = ap.parse_args(argv)
    cfg, engine = load_config(), get_engine()
    try:
        if args.cmd == "scan":
            out = scan_full(engine, cfg, args.confirm_quiet, args.resume)
        elif args.cmd == "apply":
            out = apply(engine, cfg, args.redo, countries=not args.no_country, max_batches=args.max_batches)
        elif args.cmd == "update":
            out = update(engine, cfg, args.confirm_quiet)
        else:
            out = {**summary(engine, cfg), "runs": recent_runs(engine)}
    except Refused as e:
        print(json.dumps({"error": "refused", "reason": e.reason}, ensure_ascii=False))
        return e.code
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
