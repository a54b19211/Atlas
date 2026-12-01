"""core_engine/regulatory.py（M20）：四张名单的对象和说法、接受号拆开、两条路对药（一致、不一致、只有一路）、附条件批准的每个适应症、
数据保护多存的四样、同步可重复、预演不写库、迁移 V024 只追加类别。

数据库是临时测试库 atlas_test_<随机>（同 test_objects_reset.py，真库一行不碰）；fabric 是替身，不联网。"""
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import objects, regulatory

VERSIONS = Path(__file__).resolve().parents[1] / "migration" / "versions"
APP = "application:cde_accept:"


def item(category, rid, fields, raw=None, publish="2026-11-12", vid=None):
    return {"source_id": "cde_ftjpz" if category == "附条件批准上市品种" else "cde_gs", "source_record_id": rid,
            "version_id": vid or f"v-{rid}", "first_seen_at": "2026-11-20T01:00:00Z",
            "facts": {"structured": {"category": category, "fields": fields, "raw": raw or {}, "publish_date": publish}}}


def btd(rid="r1", no="CXHL2401266", name="注射用SHR-A1811", publish="2026-11-12", **extra):
    return item("突破性治疗品种", rid, {"受理号": no, "公示日期": "2026-11-12", "公示阶段": "已纳入", "申请日期": "2026-10-12",
                                      "药品名称": name, "注册申请人": "某某公司", "公示截止日期": "2026-11-19", **extra}, publish=publish)


def claims(plan):
    out = {}
    for c in plan["claims"]:
        out.setdefault(c["predicate"], []).append(c)
    return out


def test_btd_gives_one_object_per_record_with_the_original_claims():
    plan = regulatory.regulatory_plan(btd(), set(), {})
    assert plan["object"] == {"object_id": "regulatory:cde_list:btd:r1", "kind": "regulatory", "id_scheme": "cde_list",
                              "id_value": "btd:r1", "name": "注射用SHR-A1811"}
    by = claims(plan)
    assert by["reg.list"][0]["value"] == "btd" and by["reg.stage"][0]["value"] == "已纳入"
    assert by["reg.applicant"][0]["value"] == "某某公司" and by["reg.accept_no"][0]["value"] == "CXHL2401266"
    assert by["reg.dates"][0]["value"] == {"公示日期": "2026-11-12", "公示截止日期": "2026-11-19", "申请日期": "2026-10-12"}
    assert all(c["method"] == "registry" and c["source_date"] == "2026-11-12" and c["version_id"] == "v-r1" for c in plan["claims"])
    assert "reg.application" not in by  # 图谱里没有这个受理号对象：不建、不写指向，只留原文
    assert plan["stats"]["accept_no_object"] == 1
    assert regulatory.regulatory_plan(item("别的类别", "x", {}), set(), {}) is None


def test_accept_no_none_is_not_written_and_many_numbers_are_split():
    none_plan = regulatory.regulatory_plan(btd(no="无"), {"无"}, {})
    assert "reg.accept_no" not in claims(none_plan) and "reg.application" not in claims(none_plan)
    plan = regulatory.regulatory_plan(btd(no="JXHS2400015、JYHB2600284"), {"JXHS2400015", "JYHB2600284"}, {})
    by = claims(plan)
    assert [c["value"] for c in by["reg.application"]] == [{"object_id": APP + "JXHS2400015"}, {"object_id": APP + "JYHB2600284"}]
    assert by["reg.accept_no"][0]["value"] == "JXHS2400015、JYHB2600284"  # 原文整串
    assert regulatory.split_accept_nos("A1, B2；无 ，A1") == ["A1", "B2"]


def test_two_routes_agree_differ_or_only_one():
    dev = "drug:dev_code:SHRA1811"
    agree = regulatory.regulatory_plan(btd(), {"CXHL2401266"}, {"CXHL2401266": {dev: "SHR-A1811"}})
    by = claims(agree)
    assert by["reg.drug"][0]["value"] == {"object_id": dev, "name": "SHR-A1811", "via": ["dev_code", "application"], "agree": True}
    assert "reg.drug_diff" not in by and agree["stats"]["both"] and not agree["stats"]["differ"]
    # 不一致：两个都留、标出来（名单 MIL62，受理号对象上是 MIL162）
    plan = regulatory.regulatory_plan(btd(no="CXSL2100062", name="重组人源化单克隆抗体MIL62注射液"), {"CXSL2100062"},
                                      {"CXSL2100062": {"drug:dev_code:MIL162": "MIL162"}})
    by = claims(plan)
    assert {c["value"]["object_id"]: (c["value"]["via"], c["value"]["agree"]) for c in by["reg.drug"]} == {
        "drug:dev_code:MIL62": (["dev_code"], False), "drug:dev_code:MIL162": (["application"], False)}
    assert by["reg.drug_diff"][0]["value"] == {"dev_code": ["drug:dev_code:MIL62"], "application": ["drug:dev_code:MIL162"]}
    assert plan["stats"]["differ"] and [d["object_id"] for d in plan["drug_objects"]] == ["drug:dev_code:MIL62"]
    # 只有一路：不写 agree
    only_b = claims(regulatory.regulatory_plan(btd(name="某某注射液"), {"CXHL2401266"}, {"CXHL2401266": {dev: "SHR-A1811"}}))["reg.drug"][0]["value"]
    assert only_b == {"object_id": dev, "name": "SHR-A1811", "via": ["application"]}
    only_a = claims(regulatory.regulatory_plan(btd(), set(), {}))["reg.drug"][0]["value"]
    assert only_a == {"object_id": dev, "name": "SHR-A1811", "via": ["dev_code"]}
    # 中文通用名不猜
    assert "reg.drug" not in claims(regulatory.regulatory_plan(btd(name="司美格鲁肽注射液"), set(), {}))


def test_data_protection_keeps_approval_no_period_class_and_spec():
    f = {"备注": "", "状态": "已公示", "规格": "1000 mg（40 ml）/瓶", "受理号": "JXSS2600040", "批准文号": "国药准字SJ20210018",
         "批准日期": "2026年11月25日", "注册分类": "治疗用生物制品2.2类，新增适应症", "药品名称": "奥妥珠单抗注射液", "数据保护期": "4年",
         "上市许可持有人": "－－－－;Roche Pharma (Schweiz) AG", "数据保护截止日期": "2030年11月24日"}
    plan = regulatory.regulatory_plan(item("药品试验数据保护", "d1", f, publish="2026-11-25"), set(), {})
    by = claims(plan)
    assert plan["object"]["object_id"] == "regulatory:cde_list:data_protection:d1"
    assert by["reg.stage"][0]["value"] == "已公示" and by["reg.applicant"][0]["value"].endswith("Roche Pharma (Schweiz) AG")
    assert by["reg.approval_no"][0]["value"] == "国药准字SJ20210018" and by["reg.spec"][0]["value"] == "1000 mg（40 ml）/瓶"
    assert by["reg.reg_class"][0]["value"].startswith("治疗用生物制品2.2类")
    assert by["reg.protection"][0]["value"] == {"period": "4年", "start": "2026-11-25", "end": "2030-11-24"}
    assert by["reg.dates"][0]["value"] == {"批准日期": "2026-11-25"}
    assert by["reg.list"][0]["source_date"] == "2026-11-25"


def test_conditional_has_no_accept_no_and_keeps_every_indication_with_its_approval_date():
    raw = {"ypmc": "某片", "ssxkcyr": "某公司", "list": [
        {"state": "已常规批准", "ftjpzLimit": "1", "bcftjpzDate": "2021-03-30", "instruction": "适应症甲"},
        {"state": "所附条件研究进行中", "ftjpzLimit": "5", "bcftjpzDate": "2023-01-02", "ypzczsyxq": "2028-01-01", "instruction": "适应症乙"}]}
    fields = {"药品名称": "某片", "上市许可持有人": "某公司", "适应症1": "甲（批准日期 2021-03-30）", "适应症2": "乙（批准日期 2023-01-02）"}
    plan = regulatory.regulatory_plan(item("附条件批准上市品种", "c1", fields, raw, publish="2021-03-30"), set(), {})
    by = claims(plan)
    assert "reg.accept_no" not in by and "reg.application" not in by and "reg.drug" not in by and "reg.stage" not in by
    assert by["reg.applicant"][0]["value"] == "某公司"
    assert by["reg.dates"][0]["value"] == {"批准日期": ["2021-03-30", "2023-01-02"]}
    assert by["reg.approvals"][0]["value"] == [
        {"indication": "适应症甲", "state": "已常规批准", "limit_years": "1", "approved": "2021-03-30"},
        {"indication": "适应症乙", "state": "所附条件研究进行中", "limit_years": "5", "approved": "2023-01-02", "valid_until": "2028-01-01"}]
    assert plan["object"]["object_id"] == "regulatory:cde_list:conditional:c1"


# ── 库 ────────────────────────────────────────────────────────────────
@pytest.fixture
def rengine(engine):  # noqa: F811
    with engine.begin() as conn:
        for name in ("V027__application.sql", "V024__regulatory.sql"):
            conn.exec_driver_sql((VERSIONS / name).read_text(encoding="utf-8"))
    return engine


def counts(eng):
    with eng.connect() as conn:
        return tuple(conn.execute(text(f"SELECT count(*) FROM {t}")).scalar() for t in ("atlas_objects", "atlas_claims"))


def seed_application(eng, no="CXHL2401266", dev="drug:dev_code:SHRA1811"):
    with eng.begin() as conn:
        for o in ({"object_id": APP + no, "kind": "application", "id_scheme": "cde_accept", "id_value": no, "name": "注射用SHR-A1811"},
                  {"object_id": dev, "kind": "drug", "id_scheme": "dev_code", "id_value": dev.rsplit(":", 1)[1], "name": "SHR-A1811"}):
            objects._upsert_object(conn, o)
        objects.append_claim(conn, {"subject_id": APP + no, "predicate": "app.drug", "value": {"object_id": dev, "name": "x"},
                                    "quote": "x", "method": "registry", "version_id": "va"})


def test_v024_only_appends_one_kind_and_keeps_the_others(engine):  # noqa: F811
    with engine.begin() as conn:
        conn.exec_driver_sql((VERSIONS / "V027__application.sql").read_text(encoding="utf-8"))
        conn.exec_driver_sql("ALTER TABLE atlas_objects DROP CONSTRAINT atlas_objects_kind_check")
        conn.exec_driver_sql("ALTER TABLE atlas_objects ADD CONSTRAINT atlas_objects_kind_check CHECK (kind IN "
                             "('trial','org','drug','condition','application','region'))")  # 别的卡加过的类别
        conn.exec_driver_sql((VERSIONS / "V024__regulatory.sql").read_text(encoding="utf-8"))
        conn.exec_driver_sql((VERSIONS / "V024__regulatory.sql").read_text(encoding="utf-8"))  # 再跑一遍不重复
    with engine.begin() as conn:
        for kind in ("regulatory", "region", "application", "trial"):
            conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES (:o, :k, 's', 'v', 'n')"),
                         {"o": "t:" + kind, "k": kind})
    with pytest.raises(Exception, match="kind_check"), engine.begin() as conn:
        conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES ('t:x', 'nonsense', 's', 'v', 'n')"))


def test_sync_links_the_application_and_the_drug_and_is_repeatable(rengine):
    seed_application(rengine)
    items = [btd(), btd(rid="r2", no="CXHL9999999", name="某某注射液")]  # 第二条：受理号没有对象、药名没有代号
    first = regulatory.sync_items(items, engine=rengine)
    assert first["new_objects"] == 2 and first["linked"] == 1 and first["accept_no_object"] == 1 and first["both"] == 1
    after = counts(rengine)
    with rengine.connect() as conn:
        got = {r[0]: r[1] for r in conn.execute(text("SELECT predicate, count(*) FROM atlas_claims WHERE subject_id = 'regulatory:cde_list:btd:r1' GROUP BY 1"))}
    assert got["reg.application"] == 1 and got["reg.drug"] == 1 and got["reg.list"] == 1
    again = regulatory.sync_items(items, engine=rengine)
    assert again["claims_added"] == 0 and counts(rengine) == after


def test_dry_run_writes_nothing_and_counts_what_would_be_written(rengine):
    seed_application(rengine)
    before = counts(rengine)
    dry = regulatory.sync_items([btd(), btd(rid="r2", no="CXHL9999999", name="某某注射液")], engine=rengine, dry_run=True)
    assert counts(rengine) == before
    assert dry["new_objects"] == 2 and dry["claims_added"] > 0
    real = regulatory.sync_items([btd(), btd(rid="r2", no="CXHL9999999", name="某某注射液")], engine=rengine)
    assert real["claims_added"] == dry["claims_added"] and real["new_objects"] == dry["new_objects"]


def test_queries_by_list_application_and_drug(rengine):
    seed_application(rengine)
    regulatory.sync_items([btd(), btd(rid="r2", publish="2026-11-20"), item("优先审评品种", "p1", {
        "受理号": "CXHL2401266", "公示日期": "2026-11-09", "公示阶段": "已纳入", "药品名称": "注射用SHR-A1811", "注册申请人": "某某公司"})],
        engine=rengine)
    assert len(regulatory.list_regulatory("btd", engine=rengine)) == 2
    assert [r["object_id"] for r in regulatory.list_regulatory("btd", "2026-11-15", engine=rengine)] == ["regulatory:cde_list:btd:r2"]
    assert len(regulatory.of_application("CXHL2401266", engine=rengine)) == 3  # 一个受理号下：突破两次公示、优先审评一次
    rows = regulatory.of_drug("drug:dev_code:SHRA1811", engine=rengine)
    assert len(rows) == 3 and rows[0]["drugs"][0]["via"] == ["dev_code", "application"]


def test_sync_all_filters_by_list_and_the_cli_dry_run(rengine, monkeypatch, capsys):
    seed_application(rengine)
    calls = []

    def fake(cutoff, source_id=None):
        calls.append(source_id)
        yield btd()
        yield item("优先审评品种", "p1", {"受理号": "无", "药品名称": "某药", "公示阶段": "已纳入"})

    got = regulatory.sync_all(["btd"], engine=rengine, records=fake)
    assert calls == ["cde_gs"] and got["objects"] == {"btd": 1}  # 只同步突破性治疗；优先审评那条被滤掉
    seen = {}
    monkeypatch.setattr(regulatory, "sync_all", lambda lists=None, dry_run=False: seen.update(lists=lists, dry=dry_run) or {"objects": {}})
    assert regulatory.main(["sync-all", "--list", "priority", "--dry-run"]) == 0
    assert seen == {"lists": ["priority"], "dry": True} and '"dry_run": true' in capsys.readouterr().out
