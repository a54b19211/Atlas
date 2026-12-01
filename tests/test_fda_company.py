"""core_engine/fda_company.py（M23 配套）：公司名怎么挑、非完整回应函的信怎么建对象、读接口怎么取国家。

不连库的：letter_plan、letter_day、collect、接口参数。
要一次性测试库的（同 test_sponsors.py，建 atlas_test_<随机> 再删）：lookup_countries、sync 的预演和真跑、重复跑、
  真跑走的是 judge_sponsor_countries（问模型只一次、失败的不进缓存、模型判成中国的不要复核）。"""
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import fda_company, objects
from core_engine import judgments as J

VERSIONS = Path(__file__).resolve().parents[1] / "migration" / "versions"


def crl(rid, company, letter_type="COMPLETE RESPONSE", numbers=("NDA 123456",), date="July 9, 2026"):
    return {"source_id": "fda_crl", "source_record_id": rid, "version_id": f"v-{rid}", "source_published_at": None,
            "facts": {"company_name": company, "letter_type": letter_type, "application_numbers": list(numbers),
                      "letter_date": date, "file_name": f"{rid}.pdf"}}


def recall(rid, firm, country):
    return {"source_id": "fda_api_enforcement", "source_record_id": rid, "version_id": f"v-{rid}",
            "facts": {"extra": {"recalling_firm": firm, "country": country}, "structured": {}}}


def feed(crls, recalls):
    return lambda source: iter(crls if source == "fda_crl" else recalls)


CRLS = [crl("1", "Hengrui Medicine Co., Ltd."), crl("2", "Hengrui Medicine Co. Ltd"), crl("3", "Pfizer Inc."),
        crl("4", "Acme Bio, Inc.", letter_type="Other Letter", numbers=("BLA 7",)),
        crl("5", "Beta Co", letter_type="")]
RECALLS = [recall("r1", "Jiangsu Foo Pharma Co., Ltd.", "China"), recall("r2", "Hengrui Medicine Co., Ltd.", "China"),
           recall("r3", "Taiwan Bar Corp", "Taiwan"), recall("r4", "Big US Maker Inc", "United States")]


def test_collect_asks_complete_letters_and_china_taiwan_recalls_once_per_normalised_name():
    got = fda_company.collect(feed(CRLS, RECALLS))
    assert got["crl_total"] == 5 and got["crl_complete"] == 3 and got["recall_total"] == 4
    assert got["names"] == {"hengrui medicine": "Hengrui Medicine Co., Ltd.", "pfizer": "Pfizer Inc.",
                            "jiangsu foo pharma": "Jiangsu Foo Pharma Co., Ltd.", "taiwan bar": "Taiwan Bar Corp"}
    assert got["from_crl"] & got["from_recall"] == {"hengrui medicine"}  # 两边都出现的算一个
    assert "big us maker" not in got["names"]  # 美国召回不问


def test_other_letters_become_objects_and_complete_ones_do_not():
    got = fda_company.collect(feed(CRLS, RECALLS))
    assert [p["letter_type"] for p in got["letters"]] == ["Other Letter", "(空)"]  # 信件类型空的也算"不是完整回应函"
    plan = got["letters"][0]
    assert plan["object"] == {"object_id": "regulatory:fda_list:crl:4", "kind": "regulatory", "id_scheme": "fda_list",
                              "id_value": "crl:4", "name": "Acme Bio, Inc."}
    by = {c["predicate"]: c for c in plan["claims"]}
    assert by["reg.list"]["value"] == "fda_crl" and by["reg.stage"]["value"] == "Other Letter"
    assert by["reg.applicant"]["value"] == "Acme Bio, Inc." and by["reg.accept_no"]["value"] == "BLA 7"
    assert by["reg.dates"]["value"] == {"letter_date": "2026-07-09"}
    assert all(c["method"] == "registry" and c["version_id"] == "v-4" and c["source_date"] == "2026-07-09"
               for c in plan["claims"])


def test_letter_day_reads_published_day_first_then_us_writing():
    item = crl("9", "X")
    assert fda_company.letter_day(item) == "2026-07-09"
    item["source_published_at"] = {"value": "2026-07-10T00:00:00Z"}
    assert fda_company.letter_day(item) == "2026-07-10"
    item["source_published_at"], item["facts"]["letter_date"] = None, "garbage"
    assert fda_company.letter_day(item) is None


def test_complete_response_without_record_id_is_not_an_object():
    item = crl("", "X", letter_type="Other")
    assert fda_company.letter_plan(item) is None


def test_company_countries_route_takes_at_most_100_names(monkeypatch):
    from fastapi.testclient import TestClient
    from api.routers import census as route
    from fastapi import FastAPI

    seen = {}
    monkeypatch.setattr(route.fda_company, "lookup_countries", lambda names: seen.setdefault("n", names) and [])
    app = FastAPI()
    app.include_router(route.router)
    client = TestClient(app)
    assert client.get("/api/census/company-countries", params={"name": ["A", "B"]}).json() == {"countries": []}
    assert seen["n"] == ["A", "B"]
    assert client.get("/api/census/company-countries", params={"name": [f"n{i}" for i in range(101)]}).status_code == 422
    assert client.get("/api/census/company-countries").status_code == 422


# ── 要一次性测试库 ────────────────────────────────────────────────────
@pytest.fixture
def sengine(engine):  # noqa: F811
    with engine.begin() as conn:
        for v in ("V020__census.sql", "V021__sponsors.sql", "V028__sponsors_first_pull.sql", "V065__sponsor_review_kind.sql", "V024__regulatory.sql", "V064__fda_company.sql"):
            conn.exec_driver_sql((VERSIONS / v).read_text(encoding="utf-8"))
    return engine


class Model:
    answers = {"Hengrui Medicine Co., Ltd.": "CN", "Pfizer Inc.": "US", "Jiangsu Foo Pharma Co., Ltd.": "CN"}

    def __init__(self):
        self.calls = []

    def __call__(self, name, countries):
        self.calls.append(name)
        if name in self.answers:
            return {"country": self.answers[name], "reason": f"{name} 总部", "model": "m"}
        return {"country": "unknown", "reason": "", "model": ""}  # Taiwan Bar Corp：调用失败


def test_run_asks_each_name_once_keeps_china_without_review_and_is_repeatable(sengine):
    ask = Model()
    first = fda_company.sync(sengine, dry_run=False, records=feed(CRLS, RECALLS), ask=ask)
    assert first["names"] == 4 and first["asked"] == 4 and first["ask_failed"] == 1 and first["china"] == 2
    assert first["new_objects"] == 2 and sorted(first["other_letters"]) == ["(空)", "Other Letter"]
    rows = {r["name"]: r for r in fda_company.lookup_countries(
        ["Hengrui Medicine Co. Ltd", "Pfizer Inc.", "Jiangsu Foo Pharma Co., Ltd.", "Taiwan Bar Corp"], sengine)}
    assert rows["Hengrui Medicine Co. Ltd"]["country"] == "CN" and rows["Hengrui Medicine Co. Ltd"]["method"] == "model"
    assert rows["Pfizer Inc."]["country"] == "US" and "Taiwan Bar Corp" not in rows  # 失败的不进缓存
    ask2 = Model()
    second = fda_company.sync(sengine, dry_run=False, records=feed(CRLS, RECALLS), ask=ask2)
    assert ask2.calls == ["Taiwan Bar Corp"]  # 只重问失败的
    assert second["cached"] == 3 and second["new_objects"] == 0 and second["claims_added"] == 0


def test_dry_run_counts_and_writes_nothing(sengine):
    out = fda_company.sync(sengine, dry_run=True, records=feed(CRLS, RECALLS), ask=Model())
    assert out["names"] == 4 and out["cached"] == 0 and out["to_ask"] == 4 and out["new_objects"] == 2
    with sengine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_org_country_cache")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM atlas_objects")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM atlas_claims")).scalar() == 0


def test_lookup_prefers_review_then_model_then_sponsor_table(sengine):
    with sengine.begin() as conn:
        conn.execute(text("INSERT INTO atlas_org_country_cache (name_norm, country, reason, model) VALUES "
                          "('acme', 'US', 'r', 'm'), ('beta', 'unknown', 'r', 'm'), ('gamma', 'CN', 'r', 'm')"))
        for norm, country, reviewed, kind in (("acme", "US", "CN", "human"), ("beta", "JP", None, None),
                                          ("delta", "CN", "CN", "web_search"), ("eps", "US", "CN", "model"), ("zeta", "CN", "US", "web_search")):
            conn.execute(text(
                "INSERT INTO atlas_sponsors (name_norm, name, lead_class, country, country_method, needs_review, known_trials, "
                "site_trials, cn_site_trials, reviewed_country, reviewed_at, review_kind) VALUES (:n, :n, 'INDUSTRY', :c, 'model', FALSE, "
                "1, 1, 0, :r, CASE WHEN CAST(:r AS text) IS NULL THEN NULL ELSE NOW() END, :k)"),
                {"n": norm, "c": country, "r": reviewed, "k": kind})
    got = {r["name_norm"]: r for r in fda_company.lookup_countries(["Acme Inc", "Beta", "Gamma Ltd", "Nobody", "Delta", "Eps", "Zeta"], sengine)}
    # M68：web_search/model 的复核行，国别照 reviewed_country（口径不变），但不是人核的：中国的待人核
    assert (got["delta"]["country"], got["delta"]["method"], got["delta"]["review_state"]) == ("CN", "web_search", "pending")
    assert (got["eps"]["country"], got["eps"]["method"], got["eps"]["review_state"]) == ("CN", "model", "pending")
    assert (got["zeta"]["country"], got["zeta"]["method"], got["zeta"]["review_state"]) == ("US", "web_search", None)
    assert got["acme"]["review_state"] == "confirmed"
    assert (got["acme"]["country"], got["acme"]["method"]) == ("CN", "reviewed")
    assert (got["beta"]["country"], got["beta"]["method"]) == ("JP", "sponsor_table")  # 模型答 unknown，表里有国家
    assert (got["gamma"]["country"], got["gamma"]["method"]) == ("CN", "model")
    assert "nobody" not in got


def test_model_china_is_pending_and_goes_first_in_the_review_list_others_do_not(sengine):
    fda_company.sync(sengine, dry_run=False, records=feed(CRLS, RECALLS), ask=Model())
    got = {r["name"]: r for r in fda_company.lookup_countries(
        ["Hengrui Medicine Co., Ltd.", "Pfizer Inc.", "Jiangsu Foo Pharma Co., Ltd."], sengine)}
    assert got["Hengrui Medicine Co., Ltd."]["review_state"] == "pending" and got["Jiangsu Foo Pharma Co., Ltd."]["review_state"] == "pending"
    assert got["Pfizer Inc."]["review_state"] is None and got["Pfizer Inc."]["method"] == "model"  # 判成别国：模型判定、未复核
    with sengine.connect() as conn:  # 申办方表外：org 对象 + 模型说法 + 标记；失败的名没有
        assert conn.execute(text("SELECT count(*) FROM atlas_objects WHERE kind = 'org'")).scalar_one() == 3
        v = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id = 'org:registry_name:pfizer' "
                              "AND predicate = 'org.country'")).scalar_one()
        assert v["country"] == "US" and v["via"] == "fda" and v["review_status"] == "模型判定未复核"
    out = J.pending(engine=sengine)
    fda = [r for r in out["rows"] if r.get("source") == "fda_company"]
    assert [r["object"]["name"] for r in fda] == ["Hengrui Medicine Co., Ltd.", "Jiangsu Foo Pharma Co., Ltd."]
    assert out["rows"][:2] == fda and all(r["reason"] == "模型判为中国、待人核" for r in fda)  # 排最前
    assert out["counts"]["country"] == 2  # 美国那家不进清单
    assert J.pending("country", engine=sengine)["counts"]["country"] == 2


def test_human_review_turns_pending_into_confirmed_or_rejected_and_revoke_goes_back(sengine):
    fda_company.sync(sengine, dry_run=False, records=feed(CRLS, RECALLS), ask=Model())
    yes = J.apply("country", engine=sengine, org_id="org:registry_name:hengrui medicine", country="CN", note="官网", by="甲")
    J.apply("country", engine=sengine, org_id="org:registry_name:jiangsu foo pharma", country="US", note="总部在美国", by="甲")
    got = {r["name_norm"]: r for r in fda_company.lookup_countries(["Hengrui Medicine", "Jiangsu Foo Pharma"], sengine)}
    assert (got["hengrui medicine"]["review_state"], got["hengrui medicine"]["method"]) == ("confirmed", "reviewed")
    assert (got["jiangsu foo pharma"]["review_state"], got["jiangsu foo pharma"]["country"]) == ("rejected", "US")
    assert J.pending(engine=sengine)["counts"]["country"] == 0  # 判过的不再在清单里
    J.do_revoke(engine=sengine, judgment_id=yes["judgment_id"], note="点错", by="乙")
    back = {r["name_norm"]: r for r in fda_company.lookup_countries(["Hengrui Medicine"], sengine)}
    assert back["hengrui medicine"]["review_state"] == "pending"
    assert J.pending(engine=sengine)["counts"]["country"] == 1


def test_rerun_does_not_override_a_human_review(sengine):
    fda_company.sync(sengine, dry_run=False, records=feed(CRLS, RECALLS), ask=Model())
    J.apply("country", engine=sengine, org_id="org:registry_name:hengrui medicine", country="CN", note="官网", by="甲")
    fda_company.sync(sengine, dry_run=False, records=feed(CRLS, RECALLS), ask=Model())
    with sengine.connect() as conn:
        assert conn.execute(text("SELECT method FROM atlas_claims WHERE subject_id = 'org:registry_name:hengrui medicine' "
                                 "AND predicate = 'org.country' ORDER BY claim_id DESC LIMIT 1")).scalar_one() == "reviewed"


def test_sponsor_table_names_stay_in_the_old_list_and_get_no_fda_marker(sengine):
    with sengine.begin() as conn:
        conn.execute(text("INSERT INTO atlas_sponsors (name_norm, name, lead_class, country, country_method, needs_review, "
                          "known_trials, site_trials, cn_site_trials) VALUES ('pfizer', 'Pfizer', 'INDUSTRY', 'US', 'model', FALSE, 1, 1, 0)"))
    fda_company.sync(sengine, dry_run=False, records=feed(CRLS, RECALLS), ask=Model())
    with sengine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_claims WHERE subject_id = 'org:registry_name:pfizer'")).scalar_one() == 0
