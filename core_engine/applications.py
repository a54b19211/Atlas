"""
注册申请对象和默示许可（M45）：CDE 的受理号成为 Atlas 里的 application 对象；默示许可挂在受理号上。表在 V019、V022、V027。

  sync-all   从 fabric 读接口 GET /api/fabric/records（source_id=cde_xxgk、现行版本）一页一页翻完，按两个类别建对象、追加说法：
             "受理品种信息" → app.drug_name / app.companies / app.drug_type / app.apply_type / app.reg_class / app.accept_date、
                             药名里抽得出研发代号的再加 app.drug；
             "临床试验默示许可" → app.implied_license（值 {indication, reg_class, dated}）。
  可重复跑：值和方法没变且已有来源日期的不追加；默示许可、app.drug 这种同一个受理号可以有几条的，已有同值的就不追加。
只读 fabric（GET），不直连 fabric 的库；不认机构（M45-R4，归 M28、M32）。分界日 implied_full_load_until 在 ontology/applications.json。
"""
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from loguru import logger
from sqlalchemy import text

from core_engine import objects, provenance
from core_engine.census import iter_fabric_records

RULES_FILE = Path(__file__).resolve().parents[1] / "ontology" / "applications.json"
ACCEPT, IMPLIED = "受理品种信息", "临床试验默示许可"
BEIJING = timezone(timedelta(hours=8))
BATCH = 200            # 每 200 条一个事务
LIST_CAP = 20000       # 查询接口一次最多返回的行数
MULTI_VALUED = {"app.implied_license", "app.drug"}  # 同一个受理号可以有几条不同值的说法
LIST_PREDICATES = ("app.drug_name", "app.companies", "app.drug_type", "app.apply_type", "app.reg_class", "app.accept_date")


class RulesMissing(RuntimeError):
    """ontology/applications.json 里的 implied_full_load_until 还没填。"""


# ── 规则文件 ──────────────────────────────────────────────────────────
def load_rules(path: Path = RULES_FILE) -> dict:
    """{version, implied_full_load_until: date 或 None}。分界日由产品在 M42 验收后填，人写；文件格式 {"version": "a1.<日期>.1", "implied_full_load_until": "YYYY-MM-DD"}；文件不存在抛 RulesMissing。"""
    if not path.exists():  # 产品还没建这个文件：和值为空一样，不开始同步
        raise RulesMissing("implied_full_load_until")
    doc = json.loads(path.read_text(encoding="utf-8"))
    raw = doc.get("implied_full_load_until")
    return {"version": doc["version"], "implied_full_load_until": date.fromisoformat(raw) if raw else None}


def first_seen_day(item: dict) -> date | None:
    """fabric 版本的首次看到时间（UTC）→ 北京时间的日期。"""
    raw = item.get("first_seen_at")
    if not raw:
        return None
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(BEIJING).date()


# ── 一条 fabric 版本 → 对象和说法（纯函数，不连库）──────────────────────────
def application_plan(item: dict, rules: dict) -> dict | None:
    """{object, claims, drug_objects, kind}；不是这两个类别、或没有受理号返回 None。
    默示许可行：首次看到日期（北京时间）不晚于 implied_full_load_until 的算 M42 那次全量，dated 为假、source_date 留空；
    晚于的 dated 为真、source_date 是首次看到日期（M45-R3）。"""
    structured = (item.get("facts") or {}).get("structured") or {}
    category, fields = structured.get("category"), structured.get("fields") or {}
    if category not in (ACCEPT, IMPLIED):
        return None
    accept_no = str(fields.get("受理号") or "").strip()
    if not accept_no:
        return None
    oid = objects.object_id("application", "cde_accept", accept_no)
    obj = {"object_id": oid, "kind": "application", "id_scheme": "cde_accept", "id_value": accept_no,
           "name": str(fields.get("药品名称") or "")}
    vid = item["version_id"]
    claims, drug_objects = [], []

    def claim(predicate, value, quote, source_date=None):
        claims.append({"subject_id": oid, "predicate": predicate, "value": value, "quote": quote, "method": "registry",
                       "version_id": vid, "source_date": source_date})

    if category == ACCEPT:
        accept_date = objects._day(fields.get("承办日期"))
        for predicate, column in (("app.drug_name", "药品名称"), ("app.drug_type", "药品类型"),
                                  ("app.apply_type", "申请类型")):
            value = str(fields.get(column) or "").strip()
            if value:
                claim(predicate, value, value, accept_date)
        # 注册分类：受理表的 fields 里没有这一栏，原文在原始数据的 registerkind（和默示许可的 lcmsxkRegisterkind 同一套取值）。
        # 有且不空就原样写（值和 quote 都是原文，"2.2;2.4" 不拆、不归一）；没有（2016 年的早期条目就没有）或空就不写。
        reg_class = ((structured.get("raw") or {}).get("registerkind"))
        if reg_class is not None and str(reg_class).strip():
            claim("app.reg_class", str(reg_class), str(reg_class), accept_date)
        companies = ((item.get("facts") or {}).get("extra") or {}).get("companies")
        if companies:
            claim("app.companies", list(companies), str(fields.get("企业名称") or ""), accept_date)
        if accept_date:
            claim("app.accept_date", accept_date, str(fields.get("承办日期")), accept_date)
        for code, written in objects.find_dev_codes(obj["name"]):  # M45-R5：只认研发代号，抽不出的不挂
            did = objects.object_id("drug", "dev_code", code)
            drug_objects.append({"object_id": did, "kind": "drug", "id_scheme": "dev_code", "id_value": code,
                                 "name": written})  # 12-01：名字是药名里写出来的代号（保留连字符、大小写），不带剂型；整条药名在 app.drug_name
            claim("app.drug", {"object_id": did, "name": obj["name"]}, obj["name"], accept_date)
    else:
        cutoff = rules["implied_full_load_until"]
        if cutoff is None:
            raise RulesMissing("implied_full_load_until")
        seen = first_seen_day(item)
        dated = seen is not None and seen > cutoff
        indication = str(fields.get("适应症") or "").strip()
        claim("app.implied_license",
              {"indication": indication, "reg_class": str(fields.get("注册分类") or "").strip(), "dated": dated},
              indication, seen.isoformat() if dated else None)
    return {"object": obj, "claims": claims, "drug_objects": drug_objects, "kind": category}


# ── 写库 ──────────────────────────────────────────────────────────────
def _append(conn, claim: dict) -> bool:
    """app.implied_license、app.drug：同一个受理号有同值的就不追加；其余走 objects.append_claim（M10-R2 的规则）。"""
    if claim["predicate"] in MULTI_VALUED:
        if conn.execute(text("SELECT 1 FROM atlas_claims WHERE subject_id = :s AND predicate = :p "
                             "AND value = CAST(:v AS jsonb) LIMIT 1"),
                        {"s": claim["subject_id"], "p": claim["predicate"],
                         "v": json.dumps(claim["value"], ensure_ascii=False)}).first():
            return False
    return objects.append_claim(conn, claim)


def sync_items(items: list[dict], engine=None, rules: dict | None = None) -> dict:
    """把一批 fabric 版本写进对象和说法（一个事务）。返回 {accept, implied, skipped, objects, claims_added}。"""
    from db.session import get_engine

    engine, rules = engine or get_engine(), rules or load_rules()
    plans = [application_plan(it, rules) for it in items]
    out = {"accept": 0, "implied": 0, "skipped": sum(p is None for p in plans), "claims_added": 0}
    with engine.begin() as conn:
        for plan in filter(None, plans):
            for obj in (plan["object"], *plan["drug_objects"]):
                objects._upsert_object(conn, obj)
            out["claims_added"] += sum(_append(conn, c) for c in plan["claims"])
            out["accept" if plan["kind"] == ACCEPT else "implied"] += 1
    return out


def sync_all(engine=None, records=iter_fabric_records, rules: dict | None = None) -> dict:
    """翻完 fabric 里 cde_xxgk 的现行版本，逐批写入。分界日没填就不开始（RulesMissing）。"""
    rules = rules or load_rules()
    if rules["implied_full_load_until"] is None:
        raise RulesMissing("implied_full_load_until")
    cutoff = datetime.now(timezone.utc).isoformat()
    total = {"scanned": 0, "accept": 0, "implied": 0, "skipped": 0, "claims_added": 0}
    batch = []

    def flush():
        got = sync_items(batch, engine=engine, rules=rules)
        for k in ("accept", "implied", "skipped", "claims_added"):
            total[k] += got[k]
        total["scanned"] += len(batch)
        batch.clear()

    for item in records(cutoff, source_id="cde_xxgk"):
        batch.append(item)
        if len(batch) >= BATCH:
            flush()
            if total["scanned"] % 10000 == 0:
                logger.info(f"[applications] 已读 {total['scanned']} 条")
    if batch:
        flush()
    return total


def sync_versions(version_ids: list[str], engine=None, fetch=objects.fetch_versions) -> dict:
    """POST /api/objects/sync-applications：按版本号取版本再写入。"""
    items, missing = fetch(list(dict.fromkeys(version_ids)))
    out = sync_items(items, engine=engine)
    return {**out, "missing": missing}


# ── 查询（M45-R7）──────────────────────────────────────────────────────
def period_of(d: date) -> str:
    """G5：季度写作 2026Q3。"""
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


def _sort_periods(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: (r["period"] == "unknown", r["period"]))


def list_applications(since: str | None = None, apply_type: str | None = None, drug_type: str | None = None,
                      engine=None) -> list[dict]:
    """application 对象清单：每个受理号各说法的最新值；since 是承办日期不早于；一次最多 LIST_CAP 行，承办日期新的在前。"""
    from db.session import get_engine

    sql = ("WITH l AS (SELECT DISTINCT ON (subject_id, predicate) subject_id, predicate, value, version_id, claim_id FROM atlas_claims "
           "WHERE predicate = ANY(:preds) ORDER BY subject_id, predicate, claim_id DESC), "
           "p AS (SELECT subject_id, jsonb_object_agg(predicate, value) AS v, jsonb_object_agg(predicate, version_id) AS vv, "
           "(array_agg(version_id ORDER BY claim_id DESC) FILTER (WHERE version_id IS NOT NULL))[1] AS last_ver FROM l GROUP BY subject_id) "
           "SELECT subject_id, v, vv, last_ver FROM p WHERE (CAST(:since AS text) IS NULL OR v->>'app.accept_date' >= :since) "
           "AND (CAST(:apply AS text) IS NULL OR v->>'app.apply_type' = :apply) "
           "AND (CAST(:dtype AS text) IS NULL OR v->>'app.drug_type' = :dtype) "
           "ORDER BY v->>'app.accept_date' DESC NULLS LAST, subject_id LIMIT :cap")
    with (engine or get_engine()).connect() as conn:
        rows = conn.execute(text(sql), {"preds": list(LIST_PREDICATES), "since": since or None, "apply": apply_type or None,
                                        "dtype": drug_type or None, "cap": LIST_CAP}).all()
    return [list_row(r.subject_id, r.v, r.vv, r.last_ver) for r in rows]


def list_row(subject_id: str, values: dict, versions: dict | None, last_version: str | None) -> dict:
    """（纯函数）受理号清单的一行，带出处：version_id / version_label 是这一行最新那条说法出自的原件版本，
    field_versions 是每一栏各自出自哪一版；库里没有版本号的写"版本未知"。"""
    versions = versions or {}
    row = {"object_id": subject_id, "accept_no": subject_id.split(":", 2)[2],
           **{p.removeprefix("app."): values.get(p) for p in LIST_PREDICATES},
           "field_versions": {p.removeprefix("app."): {"version_id": versions.get(p) or None, "version_label": provenance.label(versions.get(p))}
                              for p in LIST_PREDICATES if p in values}}
    return provenance.stamp(row, last_version)


def quarterly(kind: str, engine=None) -> dict:
    """按季度数（M45-R7）：{kind, rows: [{period, count, undated, members}]}；count 等于 members 的个数（算账单）。
    accept：按承办日期归季度，undated 都是 0。
    implied：dated 为真的按 source_date 归季度；dated 为假的按同一受理号的承办日期归季度并数进这一季的 undated；
    连承办日期也没有的归到 period 为 unknown 的一行。一个受理号在一个季度里只数一次。"""
    from db.session import get_engine

    if kind not in ("accept", "implied"):
        raise ValueError(kind)
    with (engine or get_engine()).connect() as conn:
        accept = {r.subject_id: date.fromisoformat(r.d) for r in conn.execute(text(
            "SELECT DISTINCT ON (subject_id) subject_id, value #>> '{}' AS d FROM atlas_claims "
            "WHERE predicate = 'app.accept_date' ORDER BY subject_id, claim_id DESC LIMIT 2000000"))}
        implied = [] if kind == "accept" else conn.execute(text(
            "SELECT subject_id, (value->>'dated')::boolean AS dated, source_date FROM atlas_claims "
            "WHERE predicate = 'app.implied_license' LIMIT 2000000")).all()
    buckets: dict[str, dict] = {}

    def put(period, subject_id, undated):
        b = buckets.setdefault(period, {"members": set(), "undated": set()})
        b["members"].add(subject_id)
        if undated:
            b["undated"].add(subject_id)

    if kind == "accept":
        for subject_id, d in accept.items():
            put(period_of(d), subject_id, False)
    else:
        for r in implied:
            if r.dated and r.source_date:
                put(period_of(r.source_date), r.subject_id, False)
            elif r.subject_id in accept:
                put(period_of(accept[r.subject_id]), r.subject_id, True)
            else:
                put("unknown", r.subject_id, False)
    rows = [{"period": p, "count": len(b["members"]), "undated": len(b["undated"]),
             "members": sorted(m.split(":", 2)[2] for m in b["members"])} for p, b in buckets.items()]
    return {"kind": kind, "rows": _sort_periods(rows)}


# ── 命令行 ────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    """python -m core_engine.applications sync-all（经 scripts/atlas.sh run）。最后一行是 JSON。"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.applications")
    parser.add_subparsers(dest="command", required=True).add_parser("sync-all", help="从 fabric 同步全部受理号和默示许可")
    parser.parse_args(argv)
    try:
        result = sync_all()
    except RulesMissing:
        print(json.dumps({"error": "implied_full_load_until_missing"}))
        return 2
    except Exception as e:  # 不带令牌、连接串，只打印错误类型
        logger.error(f"[applications] 同步失败：{type(e).__name__}")
        print(json.dumps({"error": "sync_failed", "kind": type(e).__name__}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
