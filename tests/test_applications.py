"""core_engine/applications.py（M45）：受理号对象、说法、默示许可（分界日）、药名里的研发代号、同步可重复、按季度数。

数据库是临时测试库 atlas_test_<随机>（同 test_objects_reset.py，真库一行不碰；V019、V022 之后建 V027）；fabric 是替身，不联网。"""
import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import applications

V027 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V027__application.sql"
RULES = {"version": "t", "implied_full_load_until": date(2026, 11, 28)}


def accept(no="CXSS2600014", name="注射用卡瑞利珠单抗", seen="2026-11-20T01:00:00Z", registerkind=None, **fields):
    f = {"受理号": no, "药品名称": name, "药品类型": "治疗用生物制品", "申请类型": "新药", "企业名称": "江苏恒瑞医药股份有限公司;",
         "承办日期": "2026-01-29", **fields}
    return {"source_id": "cde_xxgk", "version_id": "v-" + no + "-a", "first_seen_at": seen,
            "facts": {"extra": {"companies": ["江苏恒瑞医药股份有限公司"]},
                      "structured": {"category": "受理品种信息", "fields": f,
                                     "raw": {} if registerkind is None else {"registerkind": registerkind}}}}


def implied(no="JXSB2500132", seen="2026-11-27T10:00:00Z", indication="适应症甲", **fields):
    f = {"受理号": no, "药品名称": "SAR402663注射液", "申请人": "Sanofi", "适应症": indication, "注册分类": "1", **fields}
    return {"source_id": "cde_xxgk", "version_id": f"v-{no}-{indication}", "first_seen_at": seen,
            "facts": {"extra": {}, "structured": {"category": "临床试验默示许可", "fields": f}}}


def test_accept_row_gives_the_object_and_claims_with_the_acceptance_date_as_source_date():
    plan = applications.application_plan(accept(), RULES)
    assert plan["object"] == {"object_id": "application:cde_accept:CXSS2600014", "kind": "application", "id_scheme": "cde_accept",
                              "id_value": "CXSS2600014", "name": "注射用卡瑞利珠单抗"}
    by = {c["predicate"]: c for c in plan["claims"]}
    assert set(by) == {"app.drug_name", "app.companies", "app.drug_type", "app.apply_type", "app.accept_date"}  # 原始数据里没有 registerkind：不写 reg_class（2016 年的早期条目就是这样）
    assert by["app.companies"]["value"] == ["江苏恒瑞医药股份有限公司"] and by["app.companies"]["quote"] == "江苏恒瑞医药股份有限公司;"
    assert by["app.accept_date"]["value"] == "2026-01-29" and by["app.drug_type"]["quote"] == "治疗用生物制品"
    assert all(c["method"] == "registry" and c["source_date"] == "2026-01-29" and c["version_id"] == "v-CXSS2600014-a"
               for c in plan["claims"])
    assert plan["drug_objects"] == []  # 药名里没有研发代号：不挂（R5）


def test_reg_class_is_the_registerkind_text_verbatim_and_absent_when_missing_or_empty():
    reg = lambda **kw: [c for c in applications.application_plan(accept(**kw), RULES)["claims"] if c["predicate"] == "app.reg_class"]  # noqa: E731
    one = reg(registerkind="1")
    assert [(c["value"], c["quote"], c["source_date"]) for c in one] == [("1", "1", "2026-01-29")]
    assert [(c["value"], c["quote"]) for c in reg(registerkind="2.2;2.4")] == [("2.2;2.4", "2.2;2.4")]  # 不拆、不归一
    assert reg() == [] and reg(registerkind="") == [] and reg(registerkind="  ") == []  # 没有这个键或为空：不写


def test_dev_code_in_the_drug_name_points_to_the_drug_and_other_rows_are_skipped():
    plan = applications.application_plan(accept(no="CXHL2600088", name="HMPL-306片"), RULES)
    assert [c["value"] for c in plan["claims"] if c["predicate"] == "app.drug"] == [{"object_id": "drug:dev_code:HMPL306", "name": "HMPL-306片"}]
    assert [d["object_id"] for d in plan["drug_objects"]] == ["drug:dev_code:HMPL306"]
    assert [d["name"] for d in plan["drug_objects"]] == ["HMPL-306"]  # 不带剂型（12-01）
    for raw, name in (("重组抗VEGFR2全人源单克隆抗体（JY025）注射液", "JY025"), ("AMG 436", "AMG 436")):
        assert [d["name"] for d in applications.application_plan(accept(no="CXSL2600001", name=raw), RULES)["drug_objects"]] == [name]
    other = accept()
    other["facts"]["structured"]["category"] = "优先审评"
    assert applications.application_plan(other, RULES) is None
    assert applications.application_plan(accept(no=""), RULES) is None


def test_implied_row_is_dated_only_when_first_seen_after_the_full_load_day_beijing_time():
    plan = lambda seen: applications.application_plan(implied(seen=seen), RULES)  # noqa: E731
    first = plan("2026-11-28T15:59:00Z")["claims"][0]  # 北京 11-28 23:59：不晚于分界日，算 M42 那次全量
    assert first["value"] == {"indication": "适应症甲", "reg_class": "1", "dated": False} and first["source_date"] is None
    later = plan("2026-11-28T16:00:00Z")["claims"][0]  # 北京 11-29 00:00：晚于分界日
    assert later["value"]["dated"] is True and later["source_date"] == "2026-11-29" and later["quote"] == "适应症甲"
    assert plan("2026-11-28T15:59:00Z")["object"]["name"] == "SAR402663注射液"
    with pytest.raises(applications.RulesMissing):
        applications.application_plan(implied(), {**RULES, "implied_full_load_until": None})


def test_rules_file_has_a_version_and_a_date_or_nothing(tmp_path, monkeypatch, capsys):
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"version": "a1", "implied_full_load_until": "2026-11-28"}), encoding="utf-8")
    assert applications.load_rules(p) == {"version": "a1", "implied_full_load_until": date(2026, 11, 28)}
    p.write_text(json.dumps({"version": "a1", "implied_full_load_until": None}), encoding="utf-8")
    assert applications.load_rules(p)["implied_full_load_until"] is None
    with pytest.raises(applications.RulesMissing):  # 文件还没建：和值为空一样
        applications.load_rules(tmp_path / "none.json")


@pytest.fixture
def aengine(engine):  # noqa: F811
    with engine.begin() as conn:
        conn.exec_driver_sql(V027.read_text(encoding="utf-8"))
    return engine


def counts(eng):
    with eng.connect() as conn:
        return tuple(conn.execute(text(f"SELECT count(*) FROM {t}")).scalar() for t in ("atlas_objects", "atlas_claims"))


def test_sync_is_repeatable_implied_only_numbers_get_an_object_and_two_rows_stay_two(aengine):
    items = [accept(), accept(no="CXHL2600088", name="HMPL-306片"),
             implied(no="CXSS2600014"),                                        # 同受理号的默示许可：挂在同一个对象上
             implied(no="JXSB2500132", indication="适应症甲"), implied(no="JXSB2500132", indication="适应症乙"),  # 同受理号两行
             implied(no="JXSZ1500001", seen="2026-11-29T01:00:00Z")]            # 只在默示许可里、晚于分界日
    first = applications.sync_items(items, engine=aengine, rules=RULES)
    assert first["accept"] == 2 and first["implied"] == 4 and first["skipped"] == 0 and first["claims_added"] > 0
    after_first = counts(aengine)
    again = applications.sync_items(items, engine=aengine, rules=RULES)
    assert again["claims_added"] == 0 and counts(aengine) == after_first  # 可重复跑
    with aengine.connect() as conn:
        n = lambda sql: conn.execute(text(sql)).scalar()  # noqa: E731
        assert n("SELECT count(*) FROM atlas_objects WHERE kind='application'") == 4
        assert n("SELECT count(*) FROM atlas_claims WHERE predicate='app.implied_license' AND subject_id='application:cde_accept:JXSB2500132'") == 2
        only = [r[0] for r in conn.execute(text("SELECT predicate FROM atlas_claims WHERE subject_id='application:cde_accept:JXSZ1500001'"))]
        assert only == ["app.implied_license"]  # 只有这一条说法
        assert n("SELECT count(*) FROM atlas_objects WHERE object_id='drug:dev_code:HMPL306'") == 1
        assert n("SELECT count(*) FROM atlas_claims WHERE predicate='app.drug' AND value->>'object_id' NOT LIKE 'drug:dev_code:%'") == 0


def test_sync_all_reads_cde_xxgk_through_the_records_interface_and_refuses_without_a_cutoff_day(aengine):
    seen = []

    def records(cutoff, source_id=None):
        seen.append(source_id)
        return iter([accept(), implied()])

    got = applications.sync_all(engine=aengine, records=records, rules=RULES)
    assert seen == ["cde_xxgk"] and got["scanned"] == 2 and got["accept"] == 1 and got["implied"] == 1
    with pytest.raises(applications.RulesMissing):
        applications.sync_all(engine=aengine, records=records, rules={**RULES, "implied_full_load_until": None})
    assert seen == ["cde_xxgk"]  # 没填分界日：一页都不读


def test_quarterly_counts_by_acceptance_date_and_implied_by_source_date_or_the_acceptance_date(aengine):
    items = [accept(no="CXSS2600014", **{"承办日期": "2026-01-29"}), accept(no="CXHL2500001", **{"承办日期": "2025-12-31"}),
             accept(no="CXHL2600002", **{"承办日期": "2026-02-01"}),
             implied(no="CXSS2600014"),                                          # 名单带不出日期（全量）：按承办日期 2026Q1，数进 undated
             implied(no="CXHL2500001", seen="2026-12-05T01:00:00Z"),             # 带日期：按首次看到日期 2026Q4
             implied(no="JXSB1500009")]                                          # 连承办日期也没有：unknown
    applications.sync_items(items, engine=aengine, rules=RULES)
    acc = applications.quarterly("accept", engine=aengine)
    assert acc["kind"] == "accept"
    assert [(r["period"], r["count"], r["undated"], r["members"]) for r in acc["rows"]] == [
        ("2025Q4", 1, 0, ["CXHL2500001"]), ("2026Q1", 2, 0, ["CXHL2600002", "CXSS2600014"])]
    imp = applications.quarterly("implied", engine=aengine)
    assert [(r["period"], r["count"], r["undated"], r["members"]) for r in imp["rows"]] == [
        ("2026Q1", 1, 1, ["CXSS2600014"]), ("2026Q4", 1, 0, ["CXHL2500001"]), ("unknown", 1, 0, ["JXSB1500009"])]
    assert all(len(r["members"]) == r["count"] for r in acc["rows"] + imp["rows"])
    with pytest.raises(ValueError):
        applications.quarterly("other", engine=aengine)


def test_list_filters_by_since_apply_type_and_drug_type(aengine):
    applications.sync_items([accept(no="CXSS2600014"), accept(no="CXHL2500001", name="X药", **{"承办日期": "2025-12-31", "申请类型": "仿制", "药品类型": "化药"})],
                            engine=aengine, rules=RULES)
    nos = lambda **kw: [r["accept_no"] for r in applications.list_applications(engine=aengine, **kw)]  # noqa: E731
    assert nos() == ["CXSS2600014", "CXHL2500001"]  # 承办日期新的在前
    assert nos(since="2026-01-01") == ["CXSS2600014"] and nos(apply_type="仿制") == ["CXHL2500001"] and nos(drug_type="化药") == ["CXHL2500001"]
    row = applications.list_applications(engine=aengine, since="2026-01-01")[0]
    assert row["drug_name"] == "注射用卡瑞利珠单抗" and row["companies"] == ["江苏恒瑞医药股份有限公司"] and row["accept_date"] == "2026-01-29"


def test_sync_all_command_exits_2_when_the_cutoff_day_is_not_filled(monkeypatch, capsys):
    def missing(path=None):
        raise applications.RulesMissing("implied_full_load_until")

    monkeypatch.setattr(applications, "load_rules", missing)
    assert applications.main(["sync-all"]) == 2
    assert "implied_full_load_until_missing" in capsys.readouterr().out
