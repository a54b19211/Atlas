"""同一家公司的并排面板（kind=same_company，第二阶段 12-03）。只读。

样子和同药并排一样：{kind, object, other, question, rule, sections:[compare, origin, filings, self]}，前端可复用同药的并排表和“受理表、监管名单”栏。
程序初判不在这里。两边的“公司自己怎么说”复用国别面板的披露原件摘录（只对英文写法的申办方；取不到标 unavailable，不当成没有）。"""
from sqlalchemy import text

from core_engine import drug_panels as DP
from core_engine import evidence_panels as EP
from core_engine import key43
from core_engine.objects import normalize_name

RULE_COMPANY = ("同一家：同一个法人（改名、中英文名、繁简写法都算）；子公司：一家由另一家控股；同一集团下的不同法人不是同一家。"
                "名字像不等于是，看受理号上的申请人全称、上市名单和公司自己的披露。")
SCHEME = {"cn_name": "中文公司名（受理表、监管名单）", "registry_name": "登记库申办方的写法（英文）"}
EXCH = {"HKEX": "港交所", "NASDAQ": "纳斯达克", "NYSE": "纽交所", "OTC": "美国场外", "SSE": "上交所", "SZSE": "深交所", "BSE": "北交所"}
SAMPLE = 5
LABELS = (("name", "名字"), ("name_type", "名字从哪来"), ("listed", "上市名单"), ("key43", "43 家重点企业"), ("country", "国别"),
          ("applicant", "受理表上的申请人写法"), ("applications", "受理号数"), ("trials", "试验数"))
COMPARED = ("listed", "key43", "applicant")  # 两边都有资料才比；其余天然不同或只是数，不比


def listed_of(name: str, listed_rows: list[dict]) -> list[str]:
    """上市名单（ontology/listed_pharma.json，人写的）里名字或别名整名对上的：交易所和代码。纯函数。"""
    from core_engine.listed import norms_of

    n = normalize_name(name, org=True)
    return [f"{EXCH.get(r.get('exchange'), r.get('exchange'))} {r.get('code')}（{r.get('name_cn') or r.get('name_en')}）"
            for r in listed_rows if n and n in norms_of(r)]


def cell_state(key: str, x: list[str], y: list[str]) -> str:
    if key not in COMPARED:
        return "only"
    if not x or not y:
        return "missing"
    return "same" if {i.casefold() for i in x} & {i.casefold() for i in y} else "differ"


def _apps(conn, oid: str) -> tuple[int, list[dict], list[str]]:
    """受理号上指到这家的（app.company_ref）：个数、前几条（受理号、申请人原文、日期、药名原文）、申请人写法。只读。"""
    sids = [r[0] for r in conn.execute(text(
        "SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate = 'app.company_ref' AND jsonb_exists(value->'orgs', :o) ORDER BY subject_id DESC"), {"o": oid})]
    if not sids:
        return 0, [], []
    claims: dict[str, dict] = {}
    for sid, pred, value, quote in conn.execute(text(
            "SELECT DISTINCT ON (subject_id, predicate) subject_id, predicate, value, quote FROM atlas_claims WHERE subject_id = ANY(:s) "
            "AND predicate IN ('app.companies', 'app.accept_date', 'app.drug_name') ORDER BY subject_id, predicate, claim_id DESC"), {"s": sids[:200]}):
        claims.setdefault(sid, {})[pred] = (value, quote)
    rows = DP.filing_rows(claims)
    writes = DP._uniq(c for sid in sids[:200] for c in ((claims.get(sid, {}).get("app.companies") or ([], ""))[0] or []))
    return len(sids), rows[:SAMPLE], writes[:SAMPLE]


def _side(conn, oid: str, listed_rows: list[dict], k43: list[dict]) -> dict:
    from core_engine.companies import impact

    obj = conn.execute(text("SELECT name, id_scheme FROM atlas_objects WHERE object_id = :o"), {"o": oid}).first()
    name = (obj[0] if obj else None) or oid
    n_apps, filings, writes = _apps(conn, oid)
    imp = impact(conn, [oid]).get(oid, {})
    sp = EP._sponsor(conn, oid)
    country = []
    if sp and (sp["reviewed_country"] or sp["country"]) not in (None, "", "unknown"):
        how = {"human": "人核过", "web_search": "上网查的，没人核过", "model": "模型判的，没人核过"}.get(sp["review_kind"], "程序判的，没人核过")
        country = [f"{sp['reviewed_country'] or sp['country']}（{how}）"]
    exact, normed = key43.lookup(k43)
    hit = key43.match(name, exact, normed)
    return {"ref": oid, "name": name, "filings": filings, "cells": {
        "name": [name], "name_type": [SCHEME.get(obj[1], obj[1])] if obj else [],
        "listed": listed_of(name, listed_rows), "key43": [f"{hit[0]}（{hit[1]}）"] if hit else [], "country": country,
        "applicant": writes, "applications": [str(n_apps)], "trials": [str(imp.get("trials", 0))]}}


def _origin(conn, a: str, b: str) -> list[dict]:
    """为什么在待核里：两边之间最新一条“可能同一家 / 可能是子公司”的候选说法（来源、依据原话）。"""
    out = []
    for pred, rel in (("org.same_as_candidate", "可能是同一家"), ("org.member_of_candidate", "可能是子公司")):
        v = conn.execute(text(
            "SELECT value FROM atlas_claims WHERE predicate = :p AND ((subject_id = :a AND value->>'object_id' = :b) OR (subject_id = :b AND value->>'object_id' = :a)) "
            "ORDER BY claim_id DESC LIMIT 1"), {"p": pred, "a": a, "b": b}).scalar()
        if v:
            out.append({"relation": rel, "status": v.get("status"), "source": v.get("source_label") or "", "text": DP.clean_origin(v.get("evidence") or "")})
    return out


def company_panel(conn, a: str, b: str, sec=None) -> dict:
    import json

    from core_engine.listed import LISTED_FILE

    try:
        listed_rows = json.loads(LISTED_FILE.read_text(encoding="utf-8")).get("orgs", [])
    except (OSError, ValueError):
        listed_rows = []
    k43 = key43.load()
    sa, sb = _side(conn, a, listed_rows, k43), _side(conn, b, listed_rows, k43)
    rows = []
    for key, label in LABELS:
        x, y = sa["cells"][key], sb["cells"][key]
        rows.append({"key": key, "label": label, "a": {"values": x, "empty": not x}, "b": {"values": y, "empty": not y}, "state": cell_state(key, x, y)})
    secs = [DP._sec("compare", "两边并排", "受理表 + 上市名单 + 登记库（程序汇总）", rows=rows, differ=[r["label"] for r in rows if r["state"] == "differ"],
                    note="受理表上的申请人写法、受理号取前几条；上市名单是人写的名单；国别后面写了是谁判的。")]
    origins = _origin(conn, a, b)
    secs.append(DP._sec("origin", "为什么放在待核里", "程序记录", **({"origins": [{"ref": a, "text": f"{o['relation']}（{o['source']}）：{o['text']}"}
                                                                          for o in origins]} if origins else {"empty": True})))
    fs = [{"ref": s["ref"], "name": s["name"], "items": s["filings"]} for s in (sa, sb)]
    secs.append(DP._sec("filings", "两边在受理表里的出现（前几条）", "官方名单原文（药审中心）", **({"sides": fs} if any(f["items"] for f in fs) else {"empty": True})))
    selfs = []
    for s in (sa, sb):
        if not s["ref"].startswith(EP.ORG_PREFIX):  # 中文公司名：美国证监会原件里不会有，不去查
            selfs.append({"ref": s["ref"], "name": s["name"], "empty": True, "note": "中文公司名，美国证监会披露原件里没有；港股、A 股原件现在还摘不出这几栏"})
            continue
        try:
            got = EP.self_report(s["name"], (sec or EP.sec_fetch)(s["name"]))["section"]
            selfs.append({"ref": s["ref"], "name": s["name"], **{k: v for k, v in got.items() if k not in ("key", "title", "strength")}})
        except Exception:  # noqa: BLE001 取不到不当成没有
            selfs.append({"ref": s["ref"], "name": s["name"], "unavailable": True, "note": "暂时取不到，稍后再看"})
    secs.append(DP._sec("self", "公司自己怎么说（两边）", EP.SELF_STRENGTH, sides=selfs))
    return {"kind": "same_company", "object": {"id": a, "name": sa["name"]}, "other": {"id": b, "name": sb["name"]},
            "question": "这两家是不是同一家公司（或一家是另一家的子公司）？", "rule": RULE_COMPANY, "sections": secs}
