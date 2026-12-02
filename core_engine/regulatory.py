"""监管事项对象（M20）：药审中心四张名单进 Atlas。表在 V019、V022、V027，对象类别在 V024。

名单代号和来源（fabric 来源、facts.structured.category）：
  btd             突破性治疗品种    cde_gs
  priority        优先审评品种      cde_gs
  data_protection 药品试验数据保护  cde_gs
  conditional     附条件批准上市品种 cde_ftjpz

对象：kind=regulatory，id_scheme=cde_list，id_value=<名单代号>:<fabric 记录号>。一条名单记录一个对象，不按受理号合并（同一个号多次公示，每次的阶段和日期都有用）。
说法（method 都是 registry；version_id 是 fabric 版本号；source_date 是 publish_date；quote 是字段原文）：
  reg.list / reg.stage / reg.drug_name / reg.applicant / reg.dates / reg.accept_no     原卡
  reg.application   {object_id: application:cde_accept:<号>}，受理号拆开后每个有对象的号一条；没有对象的不建、只留 reg.accept_no 原文
  reg.drug          {object_id, name, via: [dev_code, application], agree?}：两条路（药名抽研发代号、受理号对象上 M45 写的 app.drug）并集，各记来源
  reg.drug_diff     两条路都对到药、但药不一样：{dev_code: [...], application: [...]}，两个都留、不挑
  reg.approval_no   批准文号（数据保护；别的名单原件里有的同样存）
  reg.protection    {period, start, end}：数据保护期、起止日期（起是批准日期）
  reg.reg_class     注册分类原文；reg.spec  规格原文
  reg.approvals     附条件批准：每个适应症 {indication, approved, state, limit_years, valid_until}，批准日期都存
中文通用名不用模型猜；两条路都对不到的不挂。

  python -m core_engine.regulatory sync-all [--list btd|priority|data_protection|conditional ...] [--dry-run]
只读 fabric 的读接口（census.iter_fabric_records），不直连 fabric 的库。--dry-run 只读库、不写，打印会建多少对象、多少条说法。
"""
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone

from loguru import logger
from sqlalchemy import text

from core_engine import objects, provenance
from core_engine.census import iter_fabric_records

LISTS = {  # 名单代号 → (fabric 来源, category)
    "btd": ("cde_gs", "突破性治疗品种"),
    "priority": ("cde_gs", "优先审评品种"),
    "data_protection": ("cde_gs", "药品试验数据保护"),
    "conditional": ("cde_ftjpz", "附条件批准上市品种"),
}
CODE_OF = {category: code for code, (_, category) in LISTS.items()}
BATCH = 200
MULTI_VALUED = {"reg.application", "reg.drug"}  # 同一条记录可以有几条不同值的说法；同值不再追加
SPLIT_RE = re.compile(r"[、,，;；/\s]+")
CN_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")


def _s(value) -> str:
    return str(value).strip() if value is not None else ""


def ymd(value) -> str | None:
    """2026-11-25 或 2026年11月25日 → 2026-11-25；不是日期返回 None。"""
    s = _s(value)
    m = CN_DATE_RE.search(s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return objects._day(s)


def split_accept_nos(raw) -> list[str]:
    """受理号一格里可能有几个（JXHS2400015、JYHB2600284），拆开；"无"和空的不要；去重保序。"""
    out = []
    for part in SPLIT_RE.split(_s(raw)):
        part = part.strip()
        if part and part != "无" and part not in out:
            out.append(part)
    return out


ROUTE_ORDER = ("dev_code", "application", "cn_generic")  # 三条路：药名抽研发代号、受理号上已有药（M45）、中文通用名（M61）


def combine_routes(routes: dict[str, dict[str, str]]) -> tuple[list[dict], dict | None]:
    """各条路对到的药（路名 → {药对象号: 药名}）→ (reg.drug 的值列表, reg.drug_diff 的值或 None)。
    两条以上的路都有结果才写 agree；各路结果不是同一批药就是不一致：各路都留、不挑。只有两条路时和 M20 原来的写法一样。"""
    nonempty = {v: routes[v] for v in ROUTE_ORDER if routes.get(v)}
    multi = len(nonempty) >= 2
    sets = [set(r) for r in nonempty.values()]
    same = all(x == sets[0] for x in sets) if sets else True
    ids = list(dict.fromkeys(d for r in nonempty.values() for d in r))
    values = []
    for did in ids:
        value = {"object_id": did, "name": next(r[did] for r in nonempty.values() if did in r),
                 "via": [v for v, r in nonempty.items() if did in r]}
        if multi:
            value["agree"] = same
        values.append(value)
    return values, ({v: sorted(r) for v, r in nonempty.items()} if multi and not same else None)


# ── 一条 fabric 版本 → 对象和说法（纯函数，不连库）──────────────────────────
def regulatory_plan(item: dict, app_ids: set[str], app_drugs: dict[str, dict[str, str]], words: dict | None = None,
                    cn_lookup=None) -> dict | None:
    """app_ids：图谱里已有的受理号对象的受理号；app_drugs：受理号 → {药对象号: 药名}（M45 写的 app.drug）。
    返回 {object, claims, drug_objects, stats}；不是四张名单、或没有记录号返回 None。"""
    structured = (item.get("facts") or {}).get("structured") or {}
    list_code = CODE_OF.get(structured.get("category"))
    rid = _s(item.get("source_record_id"))
    if not list_code or not rid:
        return None
    fields = structured.get("fields") or {}
    raw = structured.get("raw") or {}
    name = _s(fields.get("药品名称"))
    publish = ymd(structured.get("publish_date"))
    oid = objects.object_id("regulatory", "cde_list", f"{list_code}:{rid}")
    obj = {"object_id": oid, "kind": "regulatory", "id_scheme": "cde_list", "id_value": f"{list_code}:{rid}", "name": name}
    claims, drug_objects = [], []

    def claim(predicate, value, quote):
        claims.append({"subject_id": oid, "predicate": predicate, "value": value, "quote": quote, "method": "registry",
                       "version_id": item["version_id"], "source_date": publish})

    claim("reg.list", list_code, structured.get("category"))
    for column in ("公示阶段", "状态"):  # 数据保护那张叫"状态"
        if _s(fields.get(column)):
            claim("reg.stage", _s(fields[column]), _s(fields[column]))
            break
    if name:
        claim("reg.drug_name", name, name)
    for column in ("注册申请人", "上市许可持有人"):
        if _s(fields.get(column)):
            claim("reg.applicant", _s(fields[column]), _s(fields[column]))
            break
    dates = {c: ymd(fields.get(c)) for c in ("公示日期", "公示截止日期", "申请日期", "批准日期")}
    approvals = []
    if list_code == "conditional":  # 每个适应症一个批准日期，都存
        for entry in raw.get("list") or []:
            row = {k: _s(entry.get(src)) for k, src in (("indication", "instruction"), ("state", "state"), ("limit_years", "ftjpzLimit"))
                   if _s(entry.get(src))}
            for k, src in (("approved", "bcftjpzDate"), ("valid_until", "ypzczsyxq")):
                if ymd(entry.get(src)):
                    row[k] = ymd(entry[src])
            if row:
                approvals.append(row)
        dates["批准日期"] = sorted({a["approved"] for a in approvals if a.get("approved")}) or None
    dates = {k: v for k, v in dates.items() if v}
    if dates:
        claim("reg.dates", dates, json.dumps({k: _s(fields.get(k)) for k in dates if k in fields}, ensure_ascii=False)
              if any(k in fields for k in dates) else "")
    if approvals:
        claim("reg.approvals", approvals, "\n".join(_s(v) for k, v in sorted(fields.items()) if k.startswith("适应症")))

    accept_raw = _s(fields.get("受理号"))
    nos = split_accept_nos(accept_raw)
    if nos:
        claim("reg.accept_no", accept_raw, accept_raw)
    linked = [n for n in nos if n in app_ids]
    for n in linked:
        claim("reg.application", {"object_id": objects.object_id("application", "cde_accept", n)}, accept_raw)

    for column, predicate in (("批准文号", "reg.approval_no"), ("注册分类", "reg.reg_class"), ("规格", "reg.spec")):
        if _s(fields.get(column)):
            claim(predicate, _s(fields[column]), _s(fields[column]))
    if _s(fields.get("数据保护期")) or _s(fields.get("数据保护截止日期")):
        protection = {"period": _s(fields.get("数据保护期")), "start": ymd(fields.get("批准日期")),
                      "end": ymd(fields.get("数据保护截止日期"))}
        claim("reg.protection", {k: v for k, v in protection.items() if v},
              json.dumps({k: _s(fields.get(k)) for k in ("数据保护期", "批准日期", "数据保护截止日期") if _s(fields.get(k))}, ensure_ascii=False))

    # 和药对上：两条路。A 药名里的研发代号；B 受理号对象上已经对到的药。中文通用名不猜
    route_a = {}
    for code, written in objects.find_dev_codes(name, words):
        did = objects.object_id("drug", "dev_code", code)
        route_a[did] = written
        drug_objects.append({"object_id": did, "kind": "drug", "id_scheme": "dev_code", "id_value": code, "name": written})
    route_b = {}
    for n in linked:
        route_b.update(app_drugs.get(n, {}))
    route_c = cn_lookup(name) if cn_lookup and name else {}  # 路三：中文通用名（M61），不给查找函数就没有这一路
    values, diff = combine_routes({"dev_code": route_a, "application": route_b, "cn_generic": route_c})
    for value in values:
        claim("reg.drug", value, name)
    if diff:
        claim("reg.drug_diff", diff, name)
    both = len([r for r in (route_a, route_b, route_c) if r]) >= 2
    stats = {"list": list_code, "has_accept": bool(nos), "accept_no_object": len(nos) - len(linked), "linked": bool(linked),
             "route_a": bool(route_a), "route_b": bool(route_b), "route_c": bool(route_c), "both": both, "differ": diff is not None}
    return {"object": obj, "claims": claims, "drug_objects": drug_objects, "stats": stats}


# ── 读图谱里已有的受理号对象和它们的药 ─────────────────────────────────────
def lookup_applications(conn, items: list[dict]) -> tuple[set[str], dict[str, dict[str, str]]]:
    nos = {n for it in items for n in split_accept_nos((((it.get("facts") or {}).get("structured") or {}).get("fields") or {}).get("受理号"))}
    if not nos:
        return set(), {}
    ids = [objects.object_id("application", "cde_accept", n) for n in nos]
    have = {r[0].split(":", 2)[2] for r in conn.execute(
        text("SELECT object_id FROM atlas_objects WHERE kind = 'application' AND object_id = ANY(:ids)"), {"ids": ids})}
    drugs: dict[str, dict[str, str]] = {}
    for subject, did, dname in conn.execute(text(
            "SELECT DISTINCT c.subject_id, c.value->>'object_id', o.name FROM atlas_claims c "
            "JOIN atlas_objects o ON o.object_id = c.value->>'object_id' "
            "WHERE c.predicate = 'app.drug' AND c.subject_id = ANY(:ids)"), {"ids": ids}):
        drugs.setdefault(subject.split(":", 2)[2], {})[did] = dname
    return have, drugs


# ── 写库 ──────────────────────────────────────────────────────────────
def _would_append(conn, claim: dict) -> bool:
    if claim["predicate"] in MULTI_VALUED:
        return not conn.execute(text("SELECT 1 FROM atlas_claims WHERE subject_id = :s AND predicate = :p "
                                     "AND value = CAST(:v AS jsonb) LIMIT 1"),
                                {"s": claim["subject_id"], "p": claim["predicate"],
                                 "v": json.dumps(claim["value"], ensure_ascii=False)}).first()
    return not objects.same_claim(objects._latest(conn, claim["subject_id"], claim["predicate"]), claim)


def _append(conn, claim: dict) -> bool:
    if claim["predicate"] in MULTI_VALUED and not _would_append(conn, claim):
        return False
    return objects.append_claim(conn, claim)


def _blank() -> dict:
    return {"scanned": 0, "skipped": 0, "objects": Counter(), "new_objects": 0, "new_drug_objects": 0, "claims_added": 0,
            "claims_by_predicate": Counter(), "has_accept": 0, "linked": 0, "accept_no_object": 0, "route_a": 0, "route_b": 0,
            "either_route": 0, "both": 0, "differ": 0, "differ_examples": []}


def sync_items(items: list[dict], engine=None, dry_run: bool = False, total: dict | None = None, seen_drugs: set | None = None) -> dict:
    """一批 fabric 版本 → 对象和说法（一个事务）。dry_run 只读：数会建的对象和会追加的说法，不写。"""
    from db.session import get_engine

    engine, total = engine or get_engine(), total if total is not None else _blank()
    seen_drugs = seen_drugs if seen_drugs is not None else set()
    words = objects.load_drug_words()
    with engine.begin() as conn:
        app_ids, app_drugs = lookup_applications(conn, items)
        for item in items:
            plan = regulatory_plan(item, app_ids, app_drugs, words)
            total["scanned"] += 1
            if plan is None:
                total["skipped"] += 1
                continue
            st = plan["stats"]
            total["objects"][st["list"]] += 1
            for k in ("has_accept", "linked", "route_a", "route_b", "both", "differ"):
                total[k] += st[k]
            total["accept_no_object"] += st["accept_no_object"]
            total["either_route"] += st["route_a"] or st["route_b"]
            if st["differ"] and len(total["differ_examples"]) < 20:
                total["differ_examples"].append({"object_id": plan["object"]["object_id"], "name": plan["object"]["name"],
                                                 **next(c["value"] for c in plan["claims"] if c["predicate"] == "reg.drug_diff")})
            for obj in (plan["object"], *plan["drug_objects"]):
                exists = conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id = :o"), {"o": obj["object_id"]}).first()
                if not exists and obj["kind"] == "regulatory":
                    total["new_objects"] += 1
                elif not exists and obj["object_id"] not in seen_drugs:
                    total["new_drug_objects"] += 1
                    seen_drugs.add(obj["object_id"])
                if not dry_run:
                    objects._upsert_object(conn, obj)
            for c in plan["claims"]:
                if _would_append(conn, c) if dry_run else _append(conn, c):
                    total["claims_added"] += 1
                    total["claims_by_predicate"][c["predicate"]] += 1
    return total


def sync_all(lists: list[str] | None = None, engine=None, dry_run: bool = False, records=iter_fabric_records) -> dict:
    """翻完 fabric 里指定名单（不给就四张）的现行版本，逐批写入；可重复跑。"""
    lists = lists or list(LISTS)
    cutoff = datetime.now(timezone.utc).isoformat()
    total, seen_drugs, batch = _blank(), set(), []

    def flush():
        sync_items(batch, engine=engine, dry_run=dry_run, total=total, seen_drugs=seen_drugs)
        batch.clear()

    for source in dict.fromkeys(LISTS[c][0] for c in lists):
        wanted = {LISTS[c][1] for c in lists if LISTS[c][0] == source}
        for item in records(cutoff, source_id=source):
            if (((item.get("facts") or {}).get("structured") or {}).get("category")) not in wanted:
                continue
            batch.append(item)
            if len(batch) >= BATCH:
                flush()
                logger.info(f"[regulatory] 已读 {total['scanned']} 条")
    if batch:
        flush()
    return total


def sync_versions(version_ids: list[str], engine=None, fetch=objects.fetch_versions) -> dict:
    """POST /api/objects/sync-regulatory：按版本号取版本再写入。"""
    items, missing = fetch(list(dict.fromkeys(version_ids)))
    out = _jsonable(sync_items(items, engine=engine))
    return {**out, "missing": missing}


def _jsonable(total: dict) -> dict:
    return {k: (dict(v) if isinstance(v, Counter) else v) for k, v in total.items()}


# ── 查询（M20-R5）──────────────────────────────────────────────────────
PREDICATES = ("reg.list", "reg.stage", "reg.drug_name", "reg.applicant", "reg.dates", "reg.accept_no", "reg.approval_no",
              "reg.protection", "reg.reg_class", "reg.spec", "reg.approvals", "reg.drug_diff")


def origin_of(object_id: str) -> tuple[str | None, str | None]:
    """监管事项对象编号 → (Fabric 来源, 来源里的记录号)：regulatory:cde_list:btd:<记录号> → (cde_gs, <记录号>)。认不出的给 None。"""
    parts = object_id.split(":", 3)
    if len(parts) == 4 and parts[1] == "cde_list":
        return (LISTS[parts[2]][0] if parts[2] in LISTS else None), parts[3]
    return None, (parts[-1] if len(parts) >= 3 else None)


def bundle_rows(rows, subject_ids: list[str]) -> list[dict]:
    """（纯函数）说法行 → 每个监管事项一行。rows 按 claim_id 升序，每行有 subject_id、predicate、value、source_date、claim_id、version_id。
    出处（《09》每行带出处：哪份原件、哪一版、哪个位置）：
      source_id / source_record_id  哪份原件（Fabric 来源和记录号）
      version_id / version_label    哪一版：这一行最新那条说法出自的版本；库里没有版本号的写"版本未知"，不留空
      field_versions                哪个位置：每一栏（阶段、药名、申请人、日期……）各自出自哪一版（值没变的栏沿用旧版本的说法）"""
    out = {s: {"object_id": s, "applications": {}, "drugs": {}, "_fv": {}, "_last": None} for s in subject_ids}
    for r in rows:
        b = out[r.subject_id]
        field = r.predicate.removeprefix("reg.")
        if r.predicate == "reg.application":
            b["applications"][r.value["object_id"]] = r.value
        elif r.predicate == "reg.drug":
            b["drugs"][r.value["object_id"]] = r.value
        else:
            b[field] = r.value
            if r.predicate == "reg.list":
                b["source_date"] = r.source_date.isoformat() if r.source_date else None
        b["_fv"][field] = r.version_id or None
        b["_last"] = r.version_id or b["_last"]  # 升序：最后一条有版本号的就是最新的
    result = []
    for b in out.values():
        fv, last = b.pop("_fv"), b.pop("_last")
        if isinstance(b.get("drug_diff"), dict) and b["drug_diff"].get("revoked"):  # M61 按批次撤回的不算（T1-03）
            b.pop("drug_diff")
        source_id, record = origin_of(b["object_id"])
        row = {**b, "applications": [v["object_id"] for v in b["applications"].values()], "drugs": [v for v in b["drugs"].values() if not v.get("revoked")],
               "source_id": source_id, "source_record_id": record,
               "field_versions": {k: {"version_id": v, "version_label": provenance.label(v)} for k, v in fv.items()}}
        result.append(provenance.stamp(row, last))
    return result


def _bundle(conn, subject_ids: list[str]) -> list[dict]:
    """每个监管事项各说法的最新值；reg.application、reg.drug 是几条，按对象号去重取最新。每行带原件、版本、各栏的版本。"""
    if not subject_ids:
        return []
    rows = conn.execute(text("SELECT subject_id, predicate, value, source_date, claim_id, version_id FROM atlas_claims "
                             "WHERE subject_id = ANY(:ids) AND predicate LIKE 'reg.%' ORDER BY claim_id"), {"ids": subject_ids}).all()
    return bundle_rows(rows, subject_ids)


def _query(where: str, params: dict, engine=None) -> list[dict]:
    from db.session import get_engine

    with (engine or get_engine()).connect() as conn:
        ids = [r[0] for r in conn.execute(text(
            f"SELECT DISTINCT c.subject_id FROM atlas_claims c WHERE c.subject_id LIKE 'regulatory:%' AND {where}"), params)]
        rows = _bundle(conn, ids)
    return sorted(rows, key=lambda r: (r.get("source_date") or "", r["object_id"]), reverse=True)


def list_regulatory(list_code: str | None = None, since: str | None = None, engine=None) -> list[dict]:
    """GET /api/objects/regulatory?list=&since=：since 是来源公布日（publish_date）不早于。"""
    where = "c.predicate = 'reg.list' AND (CAST(:l AS text) IS NULL OR c.value #>> '{}' = :l) AND (CAST(:since AS date) IS NULL OR c.source_date >= CAST(:since AS date))"
    return _query(where, {"l": list_code or None, "since": since or None}, engine)


def of_drug(drug_object_id: str, engine=None) -> list[dict]:
    """GET /api/objects/drugs/{object_id}/regulatory：这个药名下的监管事项（连药被按批次撤回了的不算）。"""
    rows = _query("c.predicate = 'reg.drug' AND c.value->>'object_id' = :d", {"d": drug_object_id}, engine)
    return [r for r in rows if any(d.get("object_id") == drug_object_id for d in r["drugs"])]


def of_application(accept_no: str, engine=None) -> list[dict]:
    """GET /api/objects/applications/{accept_no}/regulatory：这个受理号下的监管事项（一个号可以在几张名单里、多次公示）。"""
    return _query("c.predicate = 'reg.application' AND c.value->>'object_id' = :a",
                  {"a": objects.object_id("application", "cde_accept", accept_no)}, engine)


# ── 命令行 ────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    """python -m core_engine.regulatory sync-all [--list ...] [--dry-run]（经 scripts/atlas.sh run）。最后一行是 JSON。"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.regulatory")
    sub = parser.add_subparsers(dest="command", required=True).add_parser("sync-all", help="从 fabric 同步四张名单")
    sub.add_argument("--list", dest="lists", action="append", choices=list(LISTS), help="只同步这张名单，可重复给；不给就四张")
    sub.add_argument("--dry-run", action="store_true", help="只读：打印会建多少对象、多少条说法，不写库")
    args = parser.parse_args(argv)
    try:
        result = sync_all(args.lists, dry_run=args.dry_run)
    except Exception as e:  # 不带令牌、连接串，只打印错误类型
        logger.error(f"[regulatory] 同步失败：{type(e).__name__}")
        print(json.dumps({"error": "sync_failed", "kind": type(e).__name__}))
        return 1
    print(json.dumps({"dry_run": args.dry_run, **_jsonable(result)}, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
