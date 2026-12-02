"""core_engine/companies.py（M66）：切名、公司对象、有出处才并、候选一律待人核、母子不并、人的判断不被机器盖、可重跑。
跑在临时测试库 atlas_test_<随机>（同 test_objects_reset.py），真库一行不碰；没有 fabric、没有模型。"""
import json
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import companies as C

V027 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V027__application.sql"
RULES = C.load_rules()
HR, HR_SH, HR_EN = "org:cn_name:江苏恒瑞医药股份有限公司", "org:cn_name:上海恒瑞医药有限公司", "org:registry_name:jiangsu hengrui pharmaceuticals"
YL, YL_EN = "org:cn_name:苏州宜联生物医药有限公司", "org:registry_name:medilink therapeutics suzhou"
SL, SL_EN = "org:cn_name:广东东阳光药业有限公司", "org:registry_name:sunshine lake pharma"
LISTED = {"version": "t1", "orgs": [
    {"name_cn": "江苏恒瑞医药股份有限公司", "name_en": "Jiangsu Hengrui Pharmaceuticals Co.,Ltd.", "aliases": ["恒瑞医药"], "exchange": "SSE",
     "code": "600276", "uscc": "9132070070404786XB", "source_note": "年报第5页",
     "subsidiaries": [{"name_cn": "上海恒瑞医药有限公司", "name_en": ""}]},
    {"name_cn": "江苏恒瑞医药股份有限公司", "name_en": "", "aliases": [], "exchange": "HKEX", "code": "01276", "uscc": None, "subsidiaries": []}]}


def obj(conn, oid, kind, name=""):
    conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES (:o, :k, 's', :v, :n) ON CONFLICT DO NOTHING"),
                 {"o": oid, "k": kind, "v": oid.split(":", 2)[2], "n": name})


def claim(conn, subject, predicate, value, method="registry"):
    conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, :p, CAST(:v AS jsonb), :m)"),
                 {"s": subject, "p": predicate, "v": json.dumps(value, ensure_ascii=False), "m": method})


@pytest.fixture
def world(engine):  # noqa: F811
    with engine.begin() as c:
        c.exec_driver_sql(V027.read_text(encoding="utf-8"))
        for n, comp in enumerate(["江苏恒瑞医药股份有限公司", "上海恒瑞医药有限公司", "广东东阳光药业有限公司\nSunshine Lake Pharma Co. Ltd.",
                                  "苏州宜联生物医药有限公司", "北京协和医院"], 1):
            obj(c, f"application:cde_accept:A{n}", "application")
            claim(c, f"application:cde_accept:A{n}", "app.companies", [comp])
        obj(c, "drug:dev_code:YL201", "drug", "YL201")
        claim(c, "application:cde_accept:A4", "app.drug", {"object_id": "drug:dev_code:YL201", "name": "YL201"})
        obj(c, YL_EN, "org", "MediLink Therapeutics (Suzhou) Co., Ltd.")
        obj(c, "trial:nct:NCT1", "trial")
        claim(c, "trial:nct:NCT1", "trial.sponsor", {"object_id": YL_EN, "name": "MediLink"})
        claim(c, "trial:nct:NCT1", "trial.test_drugs", {"drugs": [{"object_id": "drug:dev_code:YL201", "name": "YL201"}], "arm_unknown": False})
    return engine


def run(eng, **kw):
    with eng.begin() as conn:
        plan = C.build_plan(conn, RULES, listed=LISTED, **kw)
        return plan, C.apply_plan(conn, plan, RULES)


def latest(eng, subject, predicate):
    with eng.connect() as c:
        return c.execute(text("SELECT value, method FROM atlas_claims WHERE subject_id=:s AND predicate=:p ORDER BY claim_id DESC LIMIT 1"),
                         {"s": subject, "p": predicate}).first()


def test_split_names_keeps_place_parens_drops_production_notes_and_hospitals():
    s = lambda raw: C.split_names(raw, RULES)  # noqa: E731
    assert [n["name"] for n in s("百济神州（苏州）生物科技有限公司")["names"]] == ["百济神州(苏州)生物科技有限公司"]  # 全半角统一，地名括注留着
    assert [n["name"] for n in s("苏州盛迪亚生物医药有限公司（小分子SHR169106：江苏恒瑞医药股份有限公司）")["names"]] == ["苏州盛迪亚生物医药有限公司"]
    assert [n["name"] for n in s("MSD International GmbH (Singapore Branch）（制粒、压片、包衣）")["names"]] == ["MSD International GmbH (Singapore Branch)"]
    r = s("Amgen Inc.;Patheon Inc.;百济神州（北京）生物科技有限公司")
    assert [(n["lang"], n["name"]) for n in r["names"]] == [("en", "Amgen Inc."), ("en", "Patheon Inc."), ("cn", "百济神州(北京)生物科技有限公司")]
    assert s("北京协和医院")["names"] == [] and s("北京协和医院")["skipped"] == ["non_company"]
    assert "有限公司" in s("北京某某有限公司")["names"][0]["name"]  # 后缀不去


def test_joint_pair_only_when_one_company_each_side():
    assert C.joint_pair("齐鲁制药有限公司\nQilu Pharmaceutical Co., Ltd.", RULES) == ("齐鲁制药有限公司", "Qilu Pharmaceutical Co., Ltd.")
    assert C.joint_pair("A（微球生产厂：Sandoz GmbH)", RULES) is None
    assert C.split_names("Gilead Sciences, Inc./吉利德（上海）医药科技有限公司", RULES)["joint"] == []  # 斜线隔开的是两家，不是一家的两个写法


def test_build_creates_objects_refs_and_only_sourced_merges(world):
    plan, out = run(world)
    r = plan["report"]
    # T1-05：名单抄录没在已采原件里核到、库里也没出现过的（③）不写；同一字段中英并写是规则切的（②），只当候选
    assert r["same_as"] == {} and r["same_as_three_way"] == {"listed": {"③": 2}, "same_record": {"②": 1}} and r["member_of"] == 1 and r["uscc"] == 1
    assert latest(world, HR_EN, "org.same_as") is None and latest(world, "org:cn_name:恒瑞医药", "org.same_as") is None
    assert latest(world, SL_EN, "org.same_as") is None and latest(world, SL, "org.same_as_candidate")[0]["source"] == "same_record"
    assert latest(world, HR_SH, "org.member_of")[0]["group"]["object_id"] == HR and latest(world, HR_SH, "org.same_as") is None  # 子公司连到集团，不并
    assert latest(world, HR_SH, "org.member_of")[0]["valid"]["to"] == "未知"   # 名单没写起止：未知，不当现在还有效
    ref = latest(world, "application:cde_accept:A1", "app.company_ref")[0]
    assert ref["orgs"] == [HR] and ref["role"] == "申请人" and ref["role_field"] == "企业名称" and ref["valid"]["from"] == "未知"
    assert latest(world, "application:cde_accept:A5", "app.company_ref") is None and r["skipped"] == {"non_company": 1}
    assert r["applications"]["with_company"] == 4
    with world.connect() as c:  # 母子没有被并
        assert C.main_map(c).get(HR_SH) is None and C.members_of(c, HR)["subsidiaries"] == [HR_SH]
    assert latest(world, YL_EN, "org.same_as") is None   # 宜联没有出处：不并


def test_bridge_candidate_is_waiting_for_a_human_not_merged_and_rerun_is_quiet(world):
    plan, _ = run(world)
    assert sorted((c["source"], c["subject"], c["other"]) for c in plan["candidates"]) == [("same_drug_bridge", YL, YL_EN), ("same_record", SL, SL_EN)]
    v = latest(world, YL, "org.same_as_candidate")[0]
    assert v["status"] == "待人核" and v["source"] == "same_drug_bridge" and "YL201" in v["evidence"]
    with world.connect() as c:
        rows = C.pending_rows(c)
        assert rows["count"] == 2 and rows["rows"][0]["kind"] == "same_company" and rows["rows"][0]["source"] == "same_drug_bridge"
        assert rows["rows"][0]["trials"] == 1 and rows["rows"][0]["applications"] == 1 and YL_EN not in C.main_map(c)
    _, again = run(world)
    assert again["claims_appended"] == 0   # 可重跑：什么都没变就一条都不加


def test_model_and_old_dict_candidates_are_tagged_and_ranked_after_the_bridge(world):
    plan, _ = run(world, dict_aliases={7: [("苏州宜联生物医药有限公司", "zh"), ("MediLink Therapeutics (Suzhou) Co., Ltd.", "en")]},
                  model_pairs=[{"cn": "苏州宜联生物医药有限公司", "en": "MediLink Therapeutics (Suzhou) Co., Ltd.", "reason": "音译", "score": 0.7}])
    assert [c["source"] for c in plan["candidates"] if YL in (c["subject"], c["other"])] == ["same_drug_bridge"]   # 同一对只留证据最强的一个来源
    plan2, _ = run(world, model_pairs=[{"cn": "广东东阳光药业有限公司", "en": "MediLink Therapeutics (Suzhou) Co., Ltd.", "reason": "乱提"}])
    assert "model_proposal" in {c["source"] for c in plan2["candidates"]}
    with world.connect() as c:
        rows = C.pending_rows(c)["rows"]
        assert rows[0]["source"] == "same_drug_bridge" and {r["source"] for r in rows} == {"same_drug_bridge", "model_proposal", "same_record"}   # 同药桥排最前
        assert C.main_map(c).get(YL_EN) is None   # 模型提的不并


def test_human_same_overrides_and_survives_rerun_and_revoke_restores(world):
    run(world)
    with world.begin() as c:
        out = C.judge_same_company(c, org_a=YL_EN, org_b=YL, verdict="same", note="年报写明 MediLink 即宜联", by="专家甲")
    assert out["merged"] == {"from": YL_EN, "into": YL} and out["affected"]["trials_n"] == 1
    with world.connect() as c:
        assert C.main_map(c)[YL_EN] == YL and C.pending_rows(c)["count"] == 1   # 剩下的是东阳光那对同字段候选
        j = c.execute(text("SELECT claim_id, value FROM atlas_claims WHERE predicate='human.judgment'")).first()
        assert C.effect_is_latest(c, j[1], j[0])
    _, again = run(world)
    assert again["claims_appended"] == 0 and latest(world, YL_EN, "org.same_as")[1] == "reviewed"   # 机器重跑不盖人
    with world.begin() as c:
        C.restore_same_company(c, j[1], 99, "撤销")
    with world.connect() as c:
        assert YL_EN not in C.main_map(c) and C.pending_rows(c)["count"] == 2   # 撤销后回到待人核


def test_judgments_different_subsidiary_and_guards(world):
    run(world)
    with world.begin() as c:
        C.judge_same_company(c, org_a=YL, org_b=YL_EN, verdict="different", note="不是", by="专家甲")
    with world.connect() as c:
        assert C.pending_rows(c)["count"] == 1   # 剩东阳光那对
    run(world)   # 人说过不是：机器重跑不再把它放回清单
    with world.connect() as c:
        assert C.pending_rows(c)["count"] == 1
    with world.begin() as c:
        with pytest.raises(C.CompanyError) as e:
            C.judge_same_company(c, org_a=HR, org_b=HR_SH, verdict="same", note="x", by="专家甲")
        assert e.value.code == "parent_child"   # 母子不能并成一家
    with world.begin() as c:
        with pytest.raises(C.CompanyError) as e:
            C.judge_same_company(c, org_a=HR, org_b=HR_SH, verdict="same", note=" ", by="专家甲")
        assert e.value.code == "note_required"
    with world.begin() as c:
        out = C.judge_same_company(c, org_a=SL, org_b=YL, verdict="subsidiary", parent=SL, note="年报子公司表", by="专家甲")
        assert out["member_of"] == {"child": YL, "parent": SL}
    with world.begin() as c:
        with pytest.raises(C.CompanyError) as e:
            C.judge_same_company(c, org_a=YL, org_b=SL, verdict="same", note="x", by="专家甲")
        assert e.value.code == "parent_child"


def test_conflicting_listed_name_is_refused_not_guessed(world):
    listed = {"version": "t2", "orgs": [{"name_cn": "甲有限公司", "name_en": "Shared Name Ltd", "aliases": [], "exchange": "SSE", "code": "1"},
                                        {"name_cn": "乙有限公司", "name_en": "Shared Name Ltd", "aliases": [], "exchange": "SSE", "code": "2"}]}
    with world.begin() as conn:
        plan = C.build_plan(conn, RULES, listed=listed)
    assert len(plan["conflicts"]) == 1
    tw = [x for x in plan["three_way"] if x["member"] == "org:registry_name:shared name"]
    assert [x["anchor"] for x in tw] == ["org:cn_name:甲有限公司"]   # 先到先得，后一家的不并，记入冲突（T1-05：名单没核到、库里没有，③不写）
