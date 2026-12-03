"""审核页改版（第一步，国别）：依据面板、程序初判选完才给、提交时不一致要写说明、依据不够。
跑在一次性测试库（同 test_submissions.py）；美国药监局两份名单的取法用假的，不连 fabric。"""
import json
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)
from test_submissions import ORG, S, assign, n_claims, world  # noqa: F401  (fixtures)

from core_engine import evidence_panels as P

VERS = Path(__file__).resolve().parents[1] / "migration" / "versions"


@pytest.fixture
def census(world):  # noqa: F811
    with world.begin() as c:
        c.exec_driver_sql((VERS / "V020__census.sql").read_text(encoding="utf-8"))
        pull = c.execute(text("INSERT INTO atlas_census_pulls (census_id, census_version, query, started_at, finished_at, ok) "
                              "VALUES ('x', '1', 'q', NOW(), NOW(), TRUE) RETURNING pull_id")).scalar_one()
        for nct, countries in (("NCT01", ["China", "United States"]), ("NCT02", ["China"]), ("NCT03", [])):
            c.execute(text("INSERT INTO atlas_census_members (pull_id, nct, lead_sponsor_norm, countries) VALUES (:p, :n, 'alpha pharma', CAST(:c AS jsonb))"),
                      {"p": pull, "n": nct, "c": json.dumps(countries)})
        c.execute(text("UPDATE atlas_sponsors SET lead_class = 'INDUSTRY', known_trials = 3, cn_site_trials = 2, review_kind = 'web_search', "
                       "reviewed_country = 'CN', reviewed_evidence = 'https://example.com/a https://example.com/b' WHERE name_norm = 'alpha pharma'"))
    return world


def fda_ok(name):
    return {"crl": [{"company": name, "address": "1 Road, Suzhou, China", "letter_date": "05/16/2024", "url": "https://x/crl"}],
            "recalls": [{"firm": name, "country": "China", "state": "Jiangsu", "city": "Suzhou"}]}


def fda_none(name):
    return {"crl": [], "recalls": []}


def fda_down(name):
    raise RuntimeError("fabric down")


def secs(panel):
    return {s["key"]: s for s in panel["sections"]}


def test_country_panel_gives_every_section_and_no_initial(census):
    with census.connect() as c:
        pn = P.country_panel(c, ORG, fda=fda_ok, sec=lambda n: [])
    s = secs(pn)
    assert pn["rule"].startswith("内地、香港、澳门算") and pn["object"]["name"] == "Alpha Pharma"
    assert s["class"]["value"] == "公司"
    assert s["fda"]["records"][0]["city"] == "Suzhou" and s["fda"]["records"][1]["address_text"] == "1 Road, Suzhou, China"  # 地址段原样，不解析
    assert s["sites"]["strength"] == "弱，仅供参考" and s["sites"]["countries"][0] == {"country": "China", "trials": 2} and s["sites"]["trials"] == 3
    assert s["web"]["links"] == ["https://example.com/a", "https://example.com/b"] and s["web"]["note"] == "程序只存了网址，请点开看原件"
    assert s["after"]["trials"] == 3 and "老师通过后才生效" in s["after"]["text"]
    dump = json.dumps(pn, ensure_ascii=False)
    assert "pick" not in dump and "初判" not in dump  # 面板里没有程序初判


def test_empty_sections_say_so_and_failures_are_not_empty(census):
    with census.connect() as c:
        none = secs(P.country_panel(c, ORG, fda=fda_none, sec=lambda n: []))
        down = secs(P.country_panel(c, ORG, fda=fda_down, sec=lambda n: []))
        unknown = secs(P.country_panel(c, "org:registry_name:nobody", fda=fda_none, sec=lambda n: []))
    assert none["fda"]["empty"] is True and "unavailable" not in none["fda"]
    assert down["fda"]["unavailable"] is True and "empty" not in down["fda"]
    assert unknown["class"]["empty"] is True and "sites" not in unknown and unknown["after"]["trials"] == 0


def test_initial_only_by_itself_and_differs_rule(census):
    with census.connect() as c:
        pick = P.program_pick(c, "country", ORG)
    assert pick == {"pick": "CN", "how": "上网查的，没人核过"}
    assert P.differs("country", pick, "CN") is False and P.differs("country", pick, "HK") is False
    assert P.differs("country", pick, "US") is True
    assert P.differs("country", {"pick": "US"}, "JP") is True and P.differs("country", {"pick": "US"}, "US") is False
    assert P.differs("country", pick, None) is False  # 拿不准、依据不够：没有结论，不算不一致
    got = P.initial("country", ORG, answer="US", engine=census)
    assert got["has_initial"] and got["differs"] is True and P.initial("country", "org:registry_name:nobody", engine=census) == {"has_initial": False}
    assert P.panel("other_kind", "org:registry_name:x", engine=census)["unsupported"] is True
    with pytest.raises(ValueError):  # 同一家公司有面板了，要两个对象
        P.panel("same_company", "org:registry_name:x", engine=census)


def sub(eng, **kw):
    assign(eng, "u111aaa", "country", ORG, None)
    base = dict(kind="country", payload={"org_id": ORG, "country": "CN", "note": "n"}, object_id=ORG, other_id=None, submitter="u111aaa",
                group_id="g1", note="n", expect_claim_id=None, reason_code="registered_cn", engine=eng)
    return S.submit(**{**base, **kw})


def test_country_needs_basis(census):
    with pytest.raises(S.ReviewError) as e:
        sub(census, reason_code=None)
    assert e.value.code == "reason_required"
    with pytest.raises(S.ReviewError) as e:
        sub(census, reason_code="other", note="短")
    assert e.value.code == "reason_note"
    with pytest.raises(S.ReviewError) as e:  # 判了中国却选"注册地不在中国"，或反过来
        sub(census, reason_code="registered_foreign")
    assert e.value.code == "reason_side"
    with pytest.raises(S.ReviewError) as e:
        sub(census, payload={"org_id": ORG, "country": "US", "note": "n"}, reason_code="registered_cn", disagree_note="年报写总部在美国")
    assert e.value.code == "reason_side"


def test_disagreeing_with_the_program_needs_a_note_and_is_marked(census):
    wrong = {"org_id": ORG, "country": "US", "note": "n"}
    with pytest.raises(S.ReviewError) as e:
        sub(census, payload=wrong, reason_code="hq_or_main_place_foreign")
    assert e.value.code == "disagree_required"
    sid = sub(census, payload=wrong, reason_code="hq_or_main_place_foreign", disagree_note="年报首页写总部在美国",
              source_opened=["https://example.com/a"], pick_shown=True)["id"]
    row = S.list_submissions(group_id="g1", submitter=None, status=None, engine=census)["rows"][0]
    assert row["id"] == sid and row["program_pick"] == "CN" and row["program_pick_shown"] is True
    assert row["disagree_note"] == "年报首页写总部在美国" and row["source_opened"] == ["https://example.com/a"]


def test_agreeing_needs_no_disagree_note_and_records_opened(census):
    sub(census, source_opened=["https://example.com/a", "https://example.com/b"], pick_shown=True)
    row = S.list_submissions(group_id="g1", submitter=None, status=None, engine=census)["rows"][0]
    assert row["disagree_note"] is None and row["program_pick"] == "CN" and len(row["source_opened"]) == 2


def test_insufficient_is_an_exit_that_writes_nothing(census):
    before = n_claims(census)
    sid = sub(census, choice="insufficient", reason_code=None, note="缺年报首页，看不到注册地")["id"]
    row = S.list_submissions(group_id="g1", submitter=None, status=None, engine=census)["rows"][0]
    assert row["choice"] == "insufficient" and row["note"] == "缺年报首页，看不到注册地" and row["disagree_note"] is None
    assert S.approve(sid, decided_by="u9teach", engine=census)["judgment_id"] is None
    assert n_claims(census) == before
