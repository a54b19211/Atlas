"""core_engine/regions.py（M32 第一批）：地名表、按名称判、试验点省份、属地表重算、复核、字典一侧。

数据库是临时测试库 atlas_test_<随机>（同 test_sponsors.py；V019、V020、V021、V039 依次建，字典两张表用最小结构造），真库一行不碰。"""
import json
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import census, regions
from core_engine.objects import normalize_name

VERSIONS = Path(__file__).resolve().parents[1] / "migration" / "versions"


def judge(name):
    r = regions.judge_name(name)
    return r["province"], r["city"], r["ambiguous"], {(c["province_code"], c["city_code"]) for c in r["candidates"]}


def test_regions_file_is_valid_and_ambiguous_names_are_found_by_program():
    reg = regions.load_regions()
    assert len(reg["provinces"]) == 33 and sum(1 for c in reg["cities"].values() if c["province"] == "320000"
                                              and c.get("level") not in ("county", "district")) == 13
    assert sum(1 for c in reg["cities"].values() if c.get("level") == "county") == 21   # 江苏县级市 21 个（海门已撤市设区）
    assert reg["cities"]["320685"]["zh"] == "海安" and reg["cities"]["320614"]["province"] == "320000"
    assert reg["cities"]["532800"]["en"] == ["Xishuangbanna"] and reg["cities"]["632500"]["zh"] == "海南藏族自治州"
    assert {"suzhou", "taizhou", "fuzhou", "yichun", "yulin"} <= set(reg["ambiguous"])
    assert reg["defaults"] == {"suzhou": "320500"}  # 只有 Suzhou 设默认
    assert "710000" not in reg["provinces"] and not any("taiwan" in p["en"] for p in reg["raw"]["provinces"])


def test_judge_name_points_of_the_card():
    # A3：点名
    assert judge("MediLink Therapeutics (Suzhou) Co., Ltd.") == ("320000", "320500", True, {("340000", "341300")})
    p, c, amb, cand = judge("Taizhou Mabtech Pharmaceutical Co.,Ltd")
    assert p is None and cand == {("320000", "321200"), ("330000", "331000")}
    p, c, amb, cand = judge("Yantai LNC Biotechnology Singapore PTE. LTD.")
    assert p is None and ("370000", "370600") in cand
    assert judge("Xizang Haisco Pharmaceutical Co., Ltd")[0] == "540000"
    assert judge("Chendu DIAO Pharmaceutical Group CO., LTD.") == (None, None, False, set())  # 拼错的不猜
    assert judge("Chia Tai Tianqing Pharmaceutical Group Co., Ltd.")[0] is None
    assert judge("Sinovac Biotech Co., Ltd")[0] is None


@pytest.mark.parametrize("name,expected", [
    ("Jiangsu HengRui Medicine Co., Ltd.", ("320000", None)),
    ("Jiangsu Suzhou Pharma", ("320000", "320500")),             # 同时有省名：重名城市按那个省，不再有歧义
    ("Zhejiang Taizhou Bio", ("330000", "331000")),
    ("Shanghai Henlius Biotech", ("310000", "310100")),           # 直辖市：省和市
    ("Nanjing King-Friend Biochemical", ("320000", "320100")),    # 只有市名：取市和它的省
    ("Kunshan Biotech", ("320000", "320583")),                    # 江苏县级市
    ("Hong Kong Bio Ltd", ("810000", None)),
    ("Shanxi Pharma", ("140000", None)), ("Shaanxi Pharma", ("610000", None)),
    ("Jinan University Pharma", (None, None)),                    # 暨南大学不是济南
])
def test_judge_name_takes_province_and_city(name, expected):
    assert judge(name)[:2] == expected


@pytest.mark.parametrize("name,province", [
    ("Shanghai Pharma (Jiangsu) Co", None),        # 名称里有两个省：不取
    ("Beijing Biotech USA Inc", None),             # 外国字样：不取
    ("Beijing Biotech GmbH", None), ("Beijing Biotech Pty Ltd", None), ("Beijing Biotech (US) LLC", None),
    ("Taiwan Beijing Pharma", None),
])
def test_judge_name_refuses_and_writes_candidates(name, province):
    r = regions.judge_name(name)
    assert r["province"] is province and r["candidates"]


def test_chinese_full_names_need_the_place_at_the_start_or_in_brackets():
    z = regions.judge_name_zh
    assert z("江苏恒瑞医药股份有限公司")["province"] == "320000"
    assert z("苏州信达生物制药有限公司")["province"] == "320000" and z("苏州信达生物制药有限公司")["city"] == "320500"
    assert z("信达生物制药（苏州）有限公司")["city"] == "320500"
    assert z("健民药业集团股份有限公司")["province"] is None
    assert z("上海医药（江苏）有限公司")["province"] is None and z("上海医药（江苏）有限公司")["candidates"]
    assert regions.looks_like_company("江苏恒瑞医药股份有限公司") and not regions.looks_like_company("江苏省人民医院有限公司")
    assert not regions.looks_like_company("Jiangsu Pharma")


def test_site_provinces_converts_states_and_keeps_shanxi_apart_from_shaanxi():
    sp = lambda s, c=None, k=None: regions.site_provinces(s, c, k)  # noqa: E731
    assert sp(["Shanxi"])[0] == ["140000"] and sp(["Shaanxi"])[0] == ["610000"]
    assert sp(["Beijing Municipality", "Shangdong", "SH", "Guangxi Zhuang", "Xinjiang Uygur Autonomous Region"])[0] == \
        ["110000", "310000", "370000", "450000", "650000"]
    assert sp(["Please Select", "None Selected"]) == ([], ["Please Select", "None Selected"])   # 占位词不落在任何省
    assert sp(["Hangzhou"])[0] == ["330000"]                       # 城市写在 state 里
    assert sp([], ["Chengdu", "Suzhou"])[0] == ["510000"]          # 省空时用城市；重名城市不算
    assert sp(["Shanxi"], ["Chengdu"])[0] == ["140000"]            # 有省就不用城市
    assert sp([], [], ["China", "Hong Kong", "Macau"])[0] == ["810000", "820000"]


def seed(eng):
    names = [("Jiangsu HengRui Medicine Co., Ltd.", "CN", "INDUSTRY", None, None, 371, False),
             ("MediLink Therapeutics (Suzhou) Co., Ltd.", "CN", "INDUSTRY", None, None, 5, False),
             ("Taizhou Mabtech Pharmaceutical Co.,Ltd", "CN", "INDUSTRY", None, None, 3, False),
             ("Chia Tai Tianqing Pharmaceutical Group Co., Ltd.", "CN", "INDUSTRY", None, None, 90, False),
             ("Sinovac Biotech Co., Ltd", "CN", "INDUSTRY", None, None, 20, False),
             ("Acme Bio Ltd", "US", "INDUSTRY", "HK", "中美双总部；香港", 7, False),     # 复核为香港，也是双总部
             ("ModelHK Bio Ltd", "HK", "INDUSTRY", None, None, 4, False),              # 模型判香港，名称没地名
             ("Shanghai Some Hospital", "CN", "OTHER", None, None, 50, False),          # 医院：不判
             ("Pfizer", "US", "INDUSTRY", None, None, 900, False),                      # 外国
             ("Beijing Doubtful Pharma", "CN", "INDUSTRY", None, None, 6, True)]        # 待复核：不在范围
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO atlas_census_pulls (census_id, census_version, query, started_at, finished_at, rows, ok) "
                          "VALUES ('cn_drug_trials', 'v', 'q', NOW(), NOW(), 0, TRUE)"))
        for n, country, cls, rc, re_, trials, nr in names:
            conn.execute(text("INSERT INTO atlas_sponsors (name_norm, name, lead_class, country, country_method, needs_review, "
                              "known_trials, reviewed_country, reviewed_evidence) VALUES (:k, :n, :cl, :c, 'model', :nr, :t, :rc, :re)"),
                         {"k": normalize_name(n, org=True), "n": n, "cl": cls, "c": country, "nr": nr, "t": trials,
                          "rc": rc, "re": re_})
        conn.execute(text("CREATE TABLE entity_dict (id BIGSERIAL PRIMARY KEY, entity_type TEXT, canonical_data JSONB, "
                          "is_deleted BOOLEAN DEFAULT FALSE)"))
        conn.execute(text("CREATE TABLE entity_aliases (id BIGSERIAL PRIMARY KEY, dict_id BIGINT, name TEXT, lang TEXT, "
                          "is_deleted BOOLEAN DEFAULT FALSE)"))
        for i, (n, en) in enumerate([("江苏恒瑞医药股份有限公司", "Jiangsu HengRui Medicine Co., Ltd."),
                                     ("中生集团", "Sinovac Biotech Ltd."), ("北京大学人民医院", "Peking University People's Hospital"),
                                     ("苏州某某有限公司", None)], start=1):
            conn.execute(text("INSERT INTO entity_dict (id, entity_type, canonical_data) VALUES (:i, 'Company', CAST(:d AS jsonb))"),
                         {"i": i, "d": json.dumps({"name": n})})
            if en:
                conn.execute(text("INSERT INTO entity_aliases (dict_id, name, lang) VALUES (:i, :n, 'en')"), {"i": i, "n": en})
        # 同一个英文别名对上两条：不记 dict_id
        conn.execute(text("INSERT INTO entity_dict (id, entity_type, canonical_data) VALUES (9, 'Company', CAST(:d AS jsonb))"),
                     {"d": json.dumps({"name": "江苏恒瑞二号有限公司"})})
        conn.execute(text("INSERT INTO entity_aliases (dict_id, name, lang) VALUES (9, 'Jiangsu HengRui Medicine Co Ltd', 'en')"))


@pytest.fixture
def reng(engine, tmp_path):  # noqa: F811
    with engine.begin() as conn:
        for v in ("V020__census.sql", "V021__sponsors.sql", "V028__sponsors_first_pull.sql", "V039__regions.sql"):
            conn.exec_driver_sql((VERSIONS / v).read_text(encoding="utf-8"))
    seed(engine)
    return engine


def table(eng):
    with eng.connect() as conn:
        return {r.name: dict(r._mapping) for r in conn.execute(text(
            "SELECT s.name, r.* FROM atlas_sponsor_regions r JOIN atlas_sponsors s USING (name_norm)"))}


def test_recompute_scope_basis_and_points(reng, tmp_path):
    out = regions.recompute(reng, out_dir=tmp_path)
    rows = table(reng)
    # 范围：中国企业；医院、外国、待复核的没有行（A1 前两条）
    assert set(rows) == {"Jiangsu HengRui Medicine Co., Ltd.", "MediLink Therapeutics (Suzhou) Co., Ltd.",
                         "Taizhou Mabtech Pharmaceutical Co.,Ltd", "Chia Tai Tianqing Pharmaceutical Group Co., Ltd.",
                         "Sinovac Biotech Co., Ltd", "Acme Bio Ltd", "ModelHK Bio Ltd"}
    assert rows["Jiangsu HengRui Medicine Co., Ltd."]["province_code"] == "320000"
    m = rows["MediLink Therapeutics (Suzhou) Co., Ltd."]
    assert (m["province_code"], m["city_code"], m["region_basis"], m["region_ambiguous"]) == ("320000", "320500", "name", True)
    assert rows["Taizhou Mabtech Pharmaceutical Co.,Ltd"]["province_code"] is None
    assert len(rows["Taizhou Mabtech Pharmaceutical Co.,Ltd"]["region_candidates"]) == 2
    # 有省必有依据和出处；依据只有 reviewed、name
    assert all(r["region_basis"] and r["region_evidence"] for r in rows.values() if r["province_code"])
    assert {r["region_basis"] for r in rows.values()} <= {"reviewed", "name", None}
    # M7 人核为香港：取香港，依据 reviewed，出处抄复核依据；双总部单独标
    a = rows["Acme Bio Ltd"]
    assert (a["province_code"], a["region_basis"], a["region_evidence"], a["dual_hq"]) == ("810000", "reviewed", "中美双总部；香港", True)
    # 模型判香港而名称没地名：不取，写候选
    h = rows["ModelHK Bio Ltd"]
    assert h["province_code"] is None and h["region_candidates"][0]["province_code"] == "810000"
    # Sinovac：不许因为字典里挂着"中生集团"而有省；dict_id 只记录
    s = rows["Sinovac Biotech Co., Ltd"]
    assert s["province_code"] is None and s["dict_id"] == 2
    assert rows["Jiangsu HengRui Medicine Co., Ltd."]["dict_id"] is None   # 别名同时对上两条（1 和 9）：不记
    # 复核单：省空或歧义的，按试验数从多到少，Chia Tai 在最前
    review_csv = Path(out["files"]["review"]).read_text(encoding="utf-8-sig").splitlines()
    assert review_csv[1].startswith('"Chia Tai Tianqing') and ",90,,,," in review_csv[1] and "MediLink" in "".join(review_csv)
    assert Path(out["files"]["unmapped"]).exists()
    assert out["in_scope"] == 7 and out["by_basis"]["reviewed"] == 1


def test_dict_side_judges_company_full_names_only(reng, tmp_path):
    regions.recompute(reng, out_dir=tmp_path)
    with reng.connect() as conn:
        got = {r.dict_id: (r.province_code, r.region_basis) for r in conn.execute(text("SELECT * FROM atlas_org_regions"))}
    assert got[1] == ("320000", "name") and got[4] == ("320000", "name") and got[2] == (None, None)
    assert 3 not in got            # 医院不判


def test_recompute_twice_is_the_same_and_drops_names_out_of_scope(reng, tmp_path):
    regions.recompute(reng, out_dir=tmp_path)
    before = table(reng)
    with reng.begin() as conn:
        conn.execute(text("UPDATE atlas_sponsors SET needs_review = TRUE WHERE name = 'Acme Bio Ltd'"))  # 复核国家为 HK：仍在范围
        conn.execute(text("UPDATE atlas_sponsors SET lead_class = 'OTHER' WHERE name = 'Sinovac Biotech Co., Ltd'"))
    regions.recompute(reng, out_dir=tmp_path)
    after = table(reng)
    assert "Sinovac Biotech Co., Ltd" not in after and "Acme Bio Ltd" in after
    assert {k: v for k, v in before.items() if k != "Sinovac Biotech Co., Ltd"}.keys() == after.keys()
    assert [v["province_code"] for k, v in before.items() if k in after] == [after[k]["province_code"] for k in before if k in after]


def test_review_overrides_survives_recompute_and_clear_goes_back(reng, tmp_path):
    name = "Taizhou Mabtech Pharmaceutical Co.,Ltd"
    with pytest.raises(regions.ReviewError) as e:
        regions.review(reng, name=name, province="320000", city="321200", evidence="  ")   # 没有出处：拒收
    assert e.value.code == "invalid_args"
    with pytest.raises(regions.ReviewError):
        regions.review(reng, name=name, province="320000", city="331000", evidence="x")    # 市不属于这个省
    with pytest.raises(regions.ReviewError) as e:
        regions.review(reng, name="Shanghai Some Hospital", province="310000", evidence="x")
    assert e.value.code == "not_in_scope"
    with pytest.raises(regions.ReviewError) as e:
        regions.review(reng, name="No Such Co", province="310000", evidence="x")
    assert e.value.code == "no_such_sponsor"
    regions.review(reng, name=name, province="320000", city="321200", evidence="官网：泰州市医药高新区")
    regions.recompute(reng, out_dir=tmp_path)                        # 再重算，结论还在
    r = table(reng)[name]
    assert (r["province_code"], r["city_code"], r["region_basis"], r["region_evidence"]) == \
        ("320000", "321200", "reviewed", "官网：泰州市医药高新区")
    out = regions.review(reng, name=name, clear=True)               # 撤销：回到按名称判
    assert out["now"]["province_code"] is None and out["now"]["region_basis"] is None
    regions.review(reng, dict_id=4, province="320000", city="320500", evidence="官网")
    with reng.connect() as conn:
        assert conn.execute(text("SELECT region_basis FROM atlas_org_regions WHERE dict_id = 4")).scalar() == "reviewed"
    with pytest.raises(regions.ReviewError):
        regions.review(reng, dict_id=3, province="110000", evidence="x")   # 医院不在字典一侧范围


def test_main_review_without_evidence_exits_nonzero(monkeypatch, capsys):
    import db.session
    monkeypatch.setattr(db.session, "get_engine", lambda: None)
    assert regions.main(["review", "--name", "X", "--province", "320000"]) == 2
    assert "invalid_args" in capsys.readouterr().out


def test_coverage_numbers_and_the_hook_does_not_fail_the_sponsor_run(reng, engine, tmp_path):  # noqa: F811
    regions.recompute(reng, out_dir=tmp_path)
    c = regions.coverage(reng)
    assert c["a2"]["sponsors"] == 7 and c["a2"]["with_province"] == 3 and "未按集团归并" in c["caption"]
    # 钩子：属地表不存在时，只在输出里写错误，不抛
    with reng.begin() as conn:
        conn.execute(text("DROP TABLE atlas_sponsor_regions"))
    out = census._recompute_regions(reng, "cn_drug_trials", tmp_path)
    assert "error" in out


def test_v039_adds_the_tables_and_leaves_sponsors_alone(reng):
    with reng.connect() as conn:
        cols = {r[0] for r in conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name = 'atlas_sponsors'"))}
        members = {r[0] for r in conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name = 'atlas_census_members'"))}
    assert "province_code" not in cols and "cn_cities" in members          # M7 的表没动；M6 的成员表多一栏
