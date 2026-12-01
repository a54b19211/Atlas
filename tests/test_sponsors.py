"""core_engine/census.py 的申办方部分（M7）：地名表、复核规则、已知试验去重、重算、人工复核、接口读法。

数据库是临时测试库 atlas_test_<随机>（同 test_objects_reset.py，真库一行不碰；V019、V020、V021 依次建）；模型是替身，不联网。"""
import csv
import json
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import census, objects

VERSIONS = Path(__file__).resolve().parents[1] / "migration" / "versions"
REGEX = census.place_regex(census.load_places()["places"])


def test_places_file_has_at_least_60_places_and_matches_whole_words_ignoring_case():
    places = census.load_places()
    assert len(places["places"]) >= 60 and places["version"]
    find = lambda n: census.find_place(n, REGEX)  # noqa: E731
    assert find("Suzhou Raymon Pharmaceuticals") == "Suzhou"
    assert find("the university of HONG  KONG") == "HONG  KONG"
    assert find("Chinese Academy of Medical Sciences") == "Chinese"
    assert find("Shaanxi Pharma") == "Shaanxi" and find("Xi'an Janssen") == "Xi'an"
    assert find("Chinatown Bio") is None and find("Pfizer") is None and find("Taiwan Bio") is None
    assert find("Inner Mongolia Medical") == "Inner Mongolia"


@pytest.mark.parametrize("country,site,cn_site,place,cls,expected", [
    # R9 第 1 条：CN/HK/MO、有登记试验点、没有一个在中国、名称无中国地名
    ("CN", 2, 0, None, "OTHER", True), ("HK", 1, 0, None, "INDUSTRY", True), ("MO", 1, 0, None, None, True),
    ("CN", 2, 1, None, "INDUSTRY", False),      # 有中国试验点
    ("CN", 2, 0, "Suzhou", "INDUSTRY", False),  # 名称含中国地名
    # R9 第 2 条：CN/HK/MO、INDUSTRY、一个登记试验点的试验都没有、名称无中国地名；医院高校不走
    ("CN", 0, 0, None, "INDUSTRY", True), ("CN", 0, 0, None, "OTHER", False), ("CN", 0, 0, "Suzhou", "INDUSTRY", False),
    # R9 第 3 条：CN/HK/MO/unknown 以外的国家（含 TW），名称含中国地名
    ("US", 2, 0, "Shanghai", "INDUSTRY", True), ("TW", 0, 0, "Beijing", None, True), ("US", 2, 0, None, "INDUSTRY", False),
    # R9 第 4 条：unknown 且 INDUSTRY
    ("unknown", 2, 0, None, "INDUSTRY", True), ("unknown", 2, 1, "Suzhou", "INDUSTRY", True),
    ("unknown", 2, 0, None, "OTHER", False), ("unknown", 0, 0, "Suzhou", "OTHER", False)])
def test_needs_review_follows_the_four_rules_of_r9(country, site, cn_site, place, cls, expected):
    assert census.needs_review_flag(country, site, cn_site, place, cls) is expected


def test_china_sponsor_definition_prefers_the_review():
    assert census.is_china_sponsor("CN", False) and not census.is_china_sponsor("CN", True)
    assert not census.is_china_sponsor("US", False)
    assert census.is_china_sponsor("CN", True, "HK") and not census.is_china_sponsor("CN", False, "US")


def test_known_trials_are_snapshot_plus_atlas_deduped_by_nct_atlas_site_claim_wins():
    members = [{"nct": "NCT1", "name": "Acme Bio Ltd", "norm": "acme bio", "lead_class": "INDUSTRY", "countries": ["China"]},
               {"nct": "NCT2", "name": "ACME BIO", "norm": "acme bio", "lead_class": "INDUSTRY", "countries": []},
               {"nct": "NCT3", "name": "ACME BIO", "norm": "acme bio", "lead_class": "OTHER", "countries": ["Japan"]}]
    atlas_trials = [{"nct": "NCT1", "name": "Acme Bio", "norm": "acme bio", "countries": ["United States"]},  # 以 Atlas 为准
                    {"nct": "NCT2", "name": "Acme Bio", "norm": "acme bio", "countries": None},            # 没说法：用快照
                    {"nct": "NCT9", "name": "Acme Bio", "norm": "acme bio", "countries": ["Taiwan"]}]
    book = census.build_sponsors(members, atlas_trials, [{"name": "Only Atlas Co", "norm": "only atlas"}])
    acme = book["acme bio"]
    assert acme["name"] == "ACME BIO" and acme["lead_class"] == "INDUSTRY"  # 出现最多的写法、类别
    assert census.sponsor_stats(acme["trials"]) == (4, 3, 0)  # NCT1 改成美国后没有中国试验点
    assert book["only atlas"]["name"] == "Only Atlas Co" and census.sponsor_stats(book["only atlas"]["trials"]) == (0, 0, 0)
    assert book["only atlas"]["lead_class"] is None


@pytest.fixture
def sengine(engine):  # noqa: F811
    with engine.begin() as conn:
        for v in ("V020__census.sql", "V021__sponsors.sql", "V028__sponsors_first_pull.sql", "V065__sponsor_review_kind.sql"):
            conn.exec_driver_sql((VERSIONS / v).read_text(encoding="utf-8"))
    return engine


def seed(eng):
    """快照 1（ok）：4 个主申办方；Atlas：Beta Bio 有一个试验点在中国的试验对象。"""
    members = [("NCT10000001", "Alpha Pharma Co., Ltd.", "alpha pharma", ["United States"]),
               ("NCT10000002", "Suzhou Raymon Pharmaceuticals", "suzhou raymon pharmaceuticals", ["United States"]),
               ("NCT10000003", "Beta Bio", "beta bio", ["United States"]),
               ("NCT10000004", "Pfizer", "pfizer", ["China", "United States"]),
               ("NCT10000005", "Gamma Co", "gamma", ["Japan"])]
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO atlas_census_pulls (census_id, census_version, query, started_at, finished_at, "
                          "rows, ok) VALUES ('cn_drug_trials', 'c1', 'q', NOW(), NOW(), 5, TRUE)"))
        for nct, name, norm, countries in members:
            conn.execute(text("INSERT INTO atlas_census_members (pull_id, nct, lead_sponsor, lead_sponsor_norm, "
                              "lead_class, countries) VALUES (1, :n, :s, :m, 'INDUSTRY', CAST(:c AS jsonb))"),
                         {"n": nct, "s": name, "m": norm, "c": str(countries).replace("'", '"')})
        for oid, kind, scheme, value, name in (
                ("org:registry_name:beta bio", "org", "registry_name", "beta bio", "Beta Bio"),
                ("trial:nct:NCT10000009", "trial", "nct", "NCT10000009", "t")):
            conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) "
                              "VALUES (:o, :k, :s, :v, :n)"), {"o": oid, "k": kind, "s": scheme, "v": value, "n": name})
        t = "trial:nct:NCT10000009"
        objects.append_claim(conn, {"subject_id": t, "predicate": "trial.sponsor", "method": "registry", "version_id": "v",
                                    "value": {"object_id": "org:registry_name:beta bio", "name": "Beta Bio"}, "quote": "Beta Bio"})
        objects.append_claim(conn, {"subject_id": t, "predicate": "trial.site_countries", "method": "registry",
                                    "version_id": "v", "value": ["China"], "quote": "China"})


class Model:
    """替身：记每个名问了几次；Gamma Co 答不出（失败）。"""
    answers = {"Alpha Pharma Co., Ltd.": "CN", "Suzhou Raymon Pharmaceuticals": "CN", "Beta Bio": "CN", "Pfizer": "US",
               "Delta Bio": "US"}
    not_known = ("Zhang Wei", "Li Na", "Wang Fang", "Zhao Liu")  # 只看名字答不知道（有理由，不算调用失败）

    def __init__(self):
        self.calls = []

    def __call__(self, name, countries):
        self.calls.append(name)
        self.hints = getattr(self, "hints", {}) | {name: countries}
        if name in self.not_known:  # 给了试验点国家才答得出：Zhang Wei 是 CN
            return {"country": "CN" if (countries and name == "Zhang Wei") else "unknown", "reason": "人名", "model": "m"}
        if name in self.answers:
            return {"country": self.answers[name], "reason": f"{name} 总部", "model": "m"}
        return {"country": "unknown", "reason": "", "model": ""}


def rows_of(eng):
    with eng.begin() as conn:
        return {r.name: r for r in conn.execute(text("SELECT * FROM atlas_sponsors"))}


def test_recompute_flags_only_what_the_four_rules_say_asks_the_model_once_and_is_repeatable(sengine, tmp_path):
    seed(sengine)
    ask = Model()
    out = census.sponsors("cn_drug_trials", engine=sengine, ask=ask, out_dir=tmp_path)
    assert out["pull_id"] == 1 and out["sponsors"] == 5 and out["asked_model"] == 5 and out["model_failed"] == 1
    rows = rows_of(sengine)
    alpha = rows["Alpha Pharma Co., Ltd."]
    assert (alpha.country, alpha.known_trials, alpha.site_trials, alpha.cn_site_trials, alpha.needs_review) == ("CN", 1, 1, 0, True)
    raymon = rows["Suzhou Raymon Pharmaceuticals"]
    assert (raymon.needs_review, raymon.exempt_place) == (False, "Suzhou")
    beta = rows["Beta Bio"]  # 快照里的试验在美国，Atlas 里的试验在中国
    assert (beta.known_trials, beta.site_trials, beta.cn_site_trials, beta.needs_review) == (2, 2, 1, False)
    assert rows["Pfizer"].country == "US" and not rows["Pfizer"].needs_review
    assert rows["Gamma Co"].country == "unknown" and rows["Gamma Co"].needs_review  # R9 第 4 条：unknown 的 INDUSTRY
    with sengine.begin() as conn:  # 失败的不进缓存
        assert conn.execute(text("SELECT count(*) FROM atlas_org_country_cache")).scalar() == 4
    # 样例表：全部待复核 ＋ 判为中国的其余名
    with (tmp_path / "sponsor-sample-1.csv").open(encoding="utf-8-sig") as f:
        sample = list(csv.DictReader(f))
    assert [(r["group"], r["name"]) for r in sample] == [
        ("needs_review", "Alpha Pharma Co., Ltd."), ("needs_review", "Gamma Co"), ("sample", "Beta Bio"),
        ("sample", "Suzhou Raymon Pharmaceuticals"), ("new_foreign", "Pfizer")]  # Pfizer：新名、INDUSTRY、有中国试验点、判为 US
    assert all(r["is_new"] == "True" for r in sample)
    # 重算：缓存里的不再问，只重问失败的；结果不变
    ask2 = Model()
    again = census.sponsors("cn_drug_trials", engine=sengine, ask=ask2, out_dir=tmp_path)
    assert ask2.calls == ["Gamma Co"] and again["asked_model"] == 1 and again["needs_review"] == 2


def test_review_sets_the_three_columns_clears_needs_review_adds_org_claim_and_survives_recompute(sengine, tmp_path):
    seed(sengine)
    census.sponsors("cn_drug_trials", engine=sengine, ask=Model(), out_dir=tmp_path)
    got = census.review("beta bio", "us", "公司官网 about 页", by="张三", engine=sengine)  # 有 org 对象
    assert got["reviewed_country"] == "US" and got["org_claim"] is True
    r = rows_of(sengine)["Beta Bio"]
    assert (r.reviewed_country, r.reviewed_evidence, r.needs_review) == ("US", "公司官网 about 页", False) and r.reviewed_at
    with sengine.begin() as conn:
        c = conn.execute(text("SELECT method, value->>'country', quote FROM atlas_claims WHERE subject_id='org:registry_name:beta bio' "
                              "AND predicate='org.country'")).all()
    assert c == [("reviewed", "US", "公司官网 about 页")]
    assert census.review("Alpha Pharma Co., Ltd.", "CN", "年报", by="张三", engine=sengine)["org_claim"] is False  # 没有 org 对象
    assert not rows_of(sengine)["Alpha Pharma Co., Ltd."].needs_review
    out = census.sponsors("cn_drug_trials", engine=sengine, ask=Model(), out_dir=tmp_path)  # 重算后复核结论还在
    assert out["needs_review"] == 1 and out["reviewed_not_flagged"] == 1  # 表里实际 1 个（Gamma）；Alpha 按规则该标但有复核结论
    r = rows_of(sengine)
    assert r["Beta Bio"].reviewed_country == "US" and not r["Alpha Pharma Co., Ltd."].needs_review
    with pytest.raises(LookupError):
        census.review("No Such Sponsor", "CN", "x", by="张三", engine=sengine)


def test_list_sponsors_filters_by_effective_country_and_needs_review(sengine, tmp_path):
    seed(sengine)
    census.sponsors("cn_drug_trials", engine=sengine, ask=Model(), out_dir=tmp_path)
    names = lambda **kw: [r["name"] for r in census.list_sponsors(engine=sengine, **kw)]  # noqa: E731
    assert names(country="cn") == ["Alpha Pharma Co., Ltd.", "Beta Bio", "Suzhou Raymon Pharmaceuticals"]
    assert names(needs_review=True) == ["Alpha Pharma Co., Ltd.", "Gamma Co"]
    assert len(names()) == 5
    census.review("Beta Bio", "US", "官网", by="张三", engine=sengine)
    assert "Beta Bio" not in names(country="CN") and "Beta Bio" in names(country="US")


def test_trial_api_shows_the_sponsor_needs_review_and_site_countries_claim(sengine, tmp_path):
    seed(sengine)
    census.sponsors("cn_drug_trials", engine=sengine, ask=Model(), out_dir=tmp_path)
    t = objects.get_trial("NCT10000009", engine=sengine)
    assert t["sponsor"]["name"] == "Beta Bio" and t["sponsor"]["needs_review"] is False
    assert [c["value"] for c in t["claims"] if c["predicate"] == "trial.site_countries"] == [["China"]]


def test_review_command_rejects_bad_arguments(capsys):
    assert census.main(["review", "--name", "x", "--country", "CHN", "--evidence", "e", "--by", "张三"]) == 2
    assert census.main(["review", "--name", "x", "--country", "CN", "--evidence", "  ", "--by", "张三"]) == 2
    assert census.main(["review", "--name", "x", "--country", "CN", "--evidence", "e", "--by", " "]) == 2
    with pytest.raises(SystemExit) as e:  # M68：不写 --by 不让写
        census.main(["review", "--name", "x", "--country", "CN", "--evidence", "e"])
    assert e.value.code == 2
    assert '"error": "invalid_args"' in capsys.readouterr().out


def test_people_names_with_china_sites_are_asked_again_with_site_countries_and_new_names_are_sampled(sengine, tmp_path):
    seed(sengine)
    extra = [("NCT10000006", "Zhang Wei", "zhang wei", "OTHER", ["China"]), ("NCT10000007", "Li Na", "li na", "OTHER", ["Japan"]),
             ("NCT10000008", "Wang Fang", "wang fang", "INDUSTRY", ["China"]),
             ("NCT10000011", "Zhao Liu", "zhao liu", None, ["China"])]  # 类别为空：按企业对待，不走 R10
    with sengine.begin() as conn:
        for nct, name, norm, cls, countries in extra:
            conn.execute(text("INSERT INTO atlas_census_members (pull_id, nct, lead_sponsor, lead_sponsor_norm, lead_class, countries) "
                              "VALUES (1, :n, :s, :m, :k, CAST(:c AS jsonb))"),
                         {"n": nct, "s": name, "m": norm, "k": cls, "c": str(countries).replace("'", '"')})
    ask = Model()
    out = census.sponsors("cn_drug_trials", engine=sengine, ask=ask, out_dir=tmp_path)
    assert out["asked_sites"] == 1 and out["sites_failed"] == 0 and ask.hints["Zhang Wei"] == ["China"]  # R10：只有 Zhang Wei
    r = rows_of(sengine)
    assert (r["Zhang Wei"].country, r["Zhang Wei"].country_method, r["Zhang Wei"].needs_review) == ("CN", "model_sites", False)
    assert (r["Li Na"].country, r["Li Na"].country_method) == ("unknown", "model")          # 没有中国试验点：不再问
    assert (r["Wang Fang"].country, r["Wang Fang"].country_method, r["Wang Fang"].needs_review) == ("unknown", "model", True)  # 企业不走 R10
    assert (r["Zhao Liu"].country, r["Zhao Liu"].country_method, r["Zhao Liu"].needs_review) == ("unknown", "model", False)  # 类别为空也不走
    with sengine.begin() as conn:  # 两种问法的缓存分开，第二次不覆盖第一次
        assert conn.execute(text("SELECT country FROM atlas_org_country_cache WHERE name_norm='zhang wei'")).scalar() == "unknown"
        assert conn.execute(text("SELECT country FROM atlas_org_country_sites_cache WHERE name_norm='zhang wei'")).scalar() == "CN"
    ask2 = Model()
    census.sponsors("cn_drug_trials", engine=sengine, ask=ask2, out_dir=tmp_path)  # 再算：Zhang Wei 的两次结果都在缓存里
    assert "Zhang Wei" not in ask2.calls and rows_of(sengine)["Zhang Wei"].country == "CN"

    # 第 2 盘：新冒出 Delta Bio（INDUSTRY、判为 US、有中国试验点）；老的名 first_pull_id 不变
    with sengine.begin() as conn:
        conn.execute(text("INSERT INTO atlas_census_pulls (census_id, census_version, query, started_at, finished_at, rows, ok) "
                          "VALUES ('cn_drug_trials', 'c1', 'q', NOW(), NOW(), 1, TRUE)"))
        conn.execute(text("INSERT INTO atlas_census_members (pull_id, nct, lead_sponsor, lead_sponsor_norm, lead_class, countries) "
                          "SELECT 2, nct, lead_sponsor, lead_sponsor_norm, lead_class, countries FROM atlas_census_members WHERE pull_id=1"))
        conn.execute(text("INSERT INTO atlas_census_members (pull_id, nct, lead_sponsor, lead_sponsor_norm, lead_class, countries) "
                          "VALUES (2, 'NCT10000010', 'Delta Bio', 'delta bio', 'INDUSTRY', '[\"China\", \"Japan\"]')"))
    census.sponsors("cn_drug_trials", engine=sengine, ask=Model(), out_dir=tmp_path)
    r = rows_of(sengine)
    assert r["Delta Bio"].first_pull_id == 2 and r["Pfizer"].first_pull_id == 1
    sample = list(csv.DictReader((tmp_path / "sponsor-sample-2.csv").open(encoding="utf-8-sig")))
    assert [x["name"] for x in sample if x["group"] == "new_foreign"] == ["Delta Bio"]
    assert [x["is_new"] for x in sample if x["name"] == "Delta Bio"] == ["True"]
    census.review("Delta Bio", "US", "官网", by="张三", engine=sengine)  # 有复核结论的名不再进抽样表
    census.sponsors("cn_drug_trials", engine=sengine, ask=Model(), out_dir=tmp_path)
    sample = list(csv.DictReader((tmp_path / "sponsor-sample-2.csv").open(encoding="utf-8-sig")))
    assert "Delta Bio" not in [x["name"] for x in sample] and rows_of(sengine)["Delta Bio"].first_pull_id == 2


def test_failures_exit_1_but_the_sponsor_table_and_sample_are_written_and_the_snapshot_is_untouched(sengine, tmp_path, monkeypatch, capsys):
    import functools

    import db.session

    seed(sengine)
    monkeypatch.setattr(db.session, "get_engine", lambda: sengine)
    monkeypatch.setattr(census, "ask_country", Model())  # Gamma Co 答不出：算调用失败
    monkeypatch.setattr(census, "sponsors", functools.partial(census.sponsors, out_dir=tmp_path))
    def count(t):
        with sengine.connect() as conn:
            return conn.execute(text(f"SELECT count(*) FROM {t}")).scalar()

    before = (count("atlas_census_pulls"), count("atlas_census_members"))
    assert census.main(["sponsors", "cn_drug_trials"]) == 1
    last = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert last["model_failed"] == 1 and "asked_sites" in last and "sites_failed" in last and "sites_seconds" in last
    assert count("atlas_sponsors") == 5 and (tmp_path / "sponsor-sample-1.csv").exists()  # 照样写完
    assert (count("atlas_census_pulls"), count("atlas_census_members")) == before          # 快照不受影响


def test_trial_api_gives_the_effective_country_china_and_dual_hq_from_the_sponsor_table(sengine, tmp_path):
    """M13、7.0 第 17 条：雷达只读 china / dual_hq；判法是 M7-R5（有复核用复核，再加不在待复核里）。"""
    seed(sengine)
    census.sponsors("cn_drug_trials", engine=sengine, ask=Model(), out_dir=tmp_path)
    sponsor = lambda: objects.get_trial("NCT10000009", engine=sengine)["sponsor"]  # noqa: E731
    s = sponsor()
    assert (s["country"], s["china"], s["dual_hq"], s["needs_review"]) == ("CN", True, False, False)
    census.review("beta bio", "us", "公司官网 about 页", by="张三", engine=sengine)  # 模型判 CN，复核成 US
    s = sponsor()
    assert (s["country"], s["country_method"], s["china"], s["country_claim"]) == ("US", "reviewed", False, "US")  # 复核也追加了 org.country 说法
    census.review("beta bio", "cn", "中美双总部；官网", by="张三", engine=sengine)
    s = sponsor()
    assert (s["country"], s["china"], s["dual_hq"]) == ("CN", True, True)


def test_trial_api_sponsor_not_in_the_table_has_no_country_and_is_not_china(sengine):
    with sengine.begin() as conn:
        for oid, kind, scheme, value in (("org:registry_name:nobody", "org", "registry_name", "nobody"),
                                         ("trial:nct:NCT10000010", "trial", "nct", "NCT10000010")):
            conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value) VALUES (:o,:k,:s,:v)"),
                         {"o": oid, "k": kind, "s": scheme, "v": value})
        objects.append_claim(conn, {"subject_id": "trial:nct:NCT10000010", "predicate": "trial.sponsor", "method": "registry",
                                    "version_id": "v", "value": {"object_id": "org:registry_name:nobody", "name": "Nobody"},
                                    "quote": "Nobody"})
        objects.append_claim(conn, {"subject_id": "org:registry_name:nobody", "predicate": "org.country", "method": "model",
                                    "version_id": "v", "value": {"country": "CN", "reason": "x", "model": "m"}, "quote": ""})
    s = objects.get_trial("NCT10000010", engine=sengine)["sponsor"]
    assert (s["country"], s["china"], s["dual_hq"], s["needs_review"], s["country_claim"]) == (None, False, False, None, "CN")


def test_web_search_and_model_rows_keep_the_country_rule_and_a_person_makes_them_human(sengine, tmp_path):
    seed(sengine)
    census.sponsors("cn_drug_trials", engine=sengine, ask=Model(), out_dir=tmp_path)
    with sengine.begin() as conn:  # 11-30 那批：复核三栏有值但不是人核的
        conn.execute(text("UPDATE atlas_sponsors SET reviewed_country='US', reviewed_evidence='https://x.example/a', reviewed_at=NOW(), "
                          "review_kind='web_search', needs_review=FALSE WHERE name='Beta Bio'"))
    names = lambda **kw: [r["name"] for r in census.list_sponsors(engine=sengine, **kw)]  # noqa: E731
    assert "Beta Bio" in names(country="US") and "Beta Bio" not in names(country="CN")  # 口径不变：有 reviewed_country 就取它
    assert {r["name"]: r for r in census.list_sponsors(engine=sengine)}["Beta Bio"]["review_kind"] == "web_search"
    assert census.review("Beta Bio", "CN", "官网", by="张三", engine=sengine)["reviewed_country"] == "CN"
    assert {r["name"]: r for r in census.list_sponsors(engine=sengine)}["Beta Bio"]["review_kind"] == "human"


def test_migration_v065_marks_url_evidence_web_search_and_the_rest_model(sengine):
    sql = (__import__("pathlib").Path(__file__).resolve().parents[1] / "migration" / "versions" / "V065__sponsor_review_kind.sql").read_text(encoding="utf-8")
    with sengine.begin() as conn:
        conn.execute(text("ALTER TABLE atlas_sponsors DROP CONSTRAINT atlas_sponsors_review_kind_chk"))
        conn.execute(text("ALTER TABLE atlas_sponsors DROP COLUMN review_kind"))
        conn.execute(text("INSERT INTO atlas_sponsors (name_norm, name, country, country_method, reviewed_country, reviewed_evidence, reviewed_at) VALUES "
                          "('a', 'A', 'US', 'model', 'CN', 'https://a.example/x', NOW()), ('b', 'B', 'US', 'model', 'CN', '中美双总部；http://b.example', NOW()), "
                          "('c', 'C', 'US', 'model', 'CN', '凭已知', NOW()), ('d', 'D', 'US', 'model', NULL, NULL, NULL)"))
        conn.exec_driver_sql(sql)
        got = dict(conn.execute(text("SELECT name_norm, review_kind FROM atlas_sponsors")).all())
    assert got == {"a": "web_search", "b": "web_search", "c": "model", "d": None}
