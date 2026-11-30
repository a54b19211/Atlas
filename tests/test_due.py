"""core_engine/due.py（M8）：到期日、过期和将到期的边界、update_kind、申办方国家口径、截断、接口。

数据库是临时测试库 atlas_test_<随机>（同 test_objects_reset.py，真库一行不碰；V020、V021、V028 依次建）；不联网。"""
import json
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from api.routers import due as due_router
from core_engine import due

VERSIONS = Path(__file__).resolve().parents[1] / "migration" / "versions"
AS_OF = date(2026, 11, 26)  # 过期线 2026-05-30（严格早于），将到期到 2026-12-24（含）


@pytest.fixture
def dengine(engine):  # noqa: F811
    with engine.begin() as conn:
        for v in ("V020__census.sql", "V021__sponsors.sql", "V028__sponsors_first_pull.sql"):
            conn.exec_driver_sql((VERSIONS / v).read_text(encoding="utf-8"))
    return engine


def pull(eng, ok=True, finished="2026-11-28 19:00+00"):
    with eng.begin() as conn:
        return conn.execute(text("INSERT INTO atlas_census_pulls (census_id, census_version, query, started_at, finished_at, "
                                 "rows, ok) VALUES ('cn_drug_trials', 'c1', 'q', now(), :f, 0, :ok) RETURNING pull_id"),
                            {"f": finished, "ok": ok}).scalar()


def member(eng, pull_id, nct, due_text, status="RECRUITING", ptype="ESTIMATED", last="2026-01-01", sponsor="acme bio",
           phases=("PHASE3",), lead_class="INDUSTRY", states=("Anhui",)):
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO atlas_census_members (pull_id, nct, title, status, phases, last_update_posted, "
                          "primary_completion, primary_completion_type, lead_sponsor, lead_sponsor_norm, lead_class, cn_states) "
                          "VALUES (:p, :n, 't', :s, CAST(:ph AS jsonb), :l, :d, :t, :sp, :sp, :lc, CAST(:st AS jsonb))"),
                     {"p": pull_id, "n": nct, "s": status, "ph": json.dumps(list(phases)), "l": last, "d": due_text,
                      "t": ptype, "sp": sponsor, "lc": lead_class, "st": json.dumps(list(states))})


def sponsor(eng, name, country, needs_review=False, reviewed=None):
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO atlas_sponsors (name_norm, name, country, country_method, needs_review, reviewed_country) "
                          "VALUES (:n, :n, :c, 'model', :r, :rc)"), {"n": name, "c": country, "r": needs_review, "rc": reviewed})


@pytest.mark.parametrize("value,expected", [
    ("2026-05", date(2026, 5, 31)), ("2028-02", date(2028, 2, 29)), ("2026-05-14", date(2026, 5, 14)),
    ("2026", None), ("", None), (None, None), ("2026-13", None), ("2026-02-30", None)])
def test_parse_due_takes_month_end_and_refuses_what_is_not_a_date(value, expected):
    assert due.parse_due(value) == expected


def test_ladders_file_has_version_the_two_limits_and_the_four_ladders():
    doc = json.loads(due.LADDER_FILE.read_text(encoding="utf-8"))
    cfg = due.load_ladders()
    assert (cfg["overdue_days"], cfg["upcoming_days"]) == (180, 28) and doc["version"] and cfg["version"] == doc["version"]
    assert set(doc["ladders"]) == {"trial", "drug_indication", "application", "licensing_deal"}


def test_overdue_boundary_status_type_and_update_kind(dengine):
    p = pull(dengine)
    member(dengine, p, "NCT01", "2026-05-29", last="2026-06-15")                                  # 过期
    member(dengine, p, "NCT02", "2026-05-30")                                  # 刚好 180 天：不算（严格早于）
    member(dengine, p, "NCT03", "2026-04", status="ACTIVE_NOT_RECRUITING", last="2026-06-01")  # 月底 04-30，过期，更新过
    member(dengine, p, "NCT04", "2026-01-10", ptype="ACTUAL")                  # 实际日期不算
    member(dengine, p, "NCT05", "2026-01-10", status="COMPLETED")              # 已结束不算
    member(dengine, p, "NCT06", "2026-01-10", last=None)                       # 没更新过
    member(dengine, p, "NCT07", "2026", last="2026-01-01")                     # 只有年份不算
    member(dengine, p, "NCT08", None)                                          # 到期日为空不算
    member(dengine, p, "NCT09", "2026-01-10", last="2026-01-10")               # 更新日等于到期日：没更新过
    out = due.query_due(dengine, AS_OF, "overdue")
    by = {i["nct"]: i for i in out["items"]}
    assert sorted(by) == ["NCT01", "NCT03", "NCT06", "NCT09"] and out["count"] == 4 and out["pull_id"] == p
    assert [i["nct"] for i in out["items"]] == ["NCT06", "NCT09", "NCT03", "NCT01"]  # 到期日早的在前
    assert by["NCT03"]["kind"] == "followup_overdue" and by["NCT03"]["update_kind"] == "updated_still_open"
    assert by["NCT03"]["due_date"] == "2026-04-30" and by["NCT03"]["overdue_days"] == (AS_OF - date(2026, 4, 30)).days
    assert by["NCT01"]["kind"] == "open_recruiting" and by["NCT01"]["update_kind"] == "updated_still_open"
    assert by["NCT06"]["update_kind"] == "never_updated" == by["NCT09"]["update_kind"]
    assert by["NCT06"]["last_update_posted"] is None


def test_upcoming_window_includes_both_ends_counts_month_only_by_month_end_and_has_no_overdue_days(dengine):
    p = pull(dengine)
    for nct, d in (("NCT11", "2026-11-25"), ("NCT12", "2026-11-26"), ("NCT13", "2026-12-24"), ("NCT14", "2026-12-25"),
                   ("NCT15", "2026-12"), ("NCT16", "2026-11")):
        member(dengine, p, nct, d)
    got = due.query_due(dengine, AS_OF, "upcoming")
    # 2026-11 取 11-30：在窗口里；2026-12 取 12-31：不在；11-25 已过、12-25 太晚
    assert [i["nct"] for i in got["items"]] == ["NCT12", "NCT16", "NCT13"]
    assert all(i["overdue_days"] is None for i in got["items"])


def test_sponsor_country_prefers_the_review_and_a_missing_sponsor_row_is_null(dengine):
    p = pull(dengine)
    sponsor(dengine, "acme bio", "US", needs_review=False, reviewed="CN")
    sponsor(dengine, "beta bio", "CN", needs_review=True)
    member(dengine, p, "NCT21", "2026-01-10", sponsor="acme bio")
    member(dengine, p, "NCT22", "2026-01-10", sponsor="beta bio")
    member(dengine, p, "NCT23", "2026-01-10", sponsor="nobody")
    by = {i["nct"]: i for i in due.query_due(dengine, AS_OF, "overdue")["items"]}
    assert (by["NCT21"]["sponsor_country"], by["NCT21"]["needs_review"]) == ("CN", False)
    assert (by["NCT22"]["sponsor_country"], by["NCT22"]["needs_review"]) == ("CN", True)
    assert (by["NCT23"]["sponsor_country"], by["NCT23"]["needs_review"]) == (None, None)


def test_jiangsu_site_phase_and_lead_class_filters(dengine):
    p = pull(dengine)
    member(dengine, p, "NCT31", "2026-01-10", states=("Jiangsu",))
    member(dengine, p, "NCT32", "2026-01-10", states=("jiangsu province", "Anhui"), phases=("PHASE2",))
    member(dengine, p, "NCT33", "2026-01-10", states=("Zhejiang",), lead_class="OTHER")
    by = {i["nct"]: i for i in due.query_due(dengine, AS_OF, "overdue")["items"]}
    assert (by["NCT31"]["jiangsu_site"], by["NCT32"]["jiangsu_site"], by["NCT33"]["jiangsu_site"]) == (True, True, False)
    assert [i["nct"] for i in due.query_due(dengine, AS_OF, "overdue", phase="PHASE3")["items"]] == ["NCT31", "NCT33"]
    assert [i["nct"] for i in due.query_due(dengine, AS_OF, "overdue", lead_class="OTHER")["items"]] == ["NCT33"]


def test_latest_ok_pull_is_used_and_no_ok_pull_is_an_error(dengine):
    with pytest.raises(due.NoOkPull):
        due.query_due(dengine, AS_OF, "overdue")
    old = pull(dengine, ok=True, finished="2026-11-21 19:00+00")
    pull(dengine, ok=False, finished="2026-11-28 19:00+00")
    member(dengine, old, "NCT41", "2026-01-10")
    out = due.query_due(dengine, AS_OF, "overdue")
    assert out["pull_id"] == old and out["pull_finished_at"].startswith("2026-11-21") and out["count"] == 1


def test_limit_truncates_the_items_but_count_is_the_total(dengine):
    p = pull(dengine)
    for n in range(3):
        member(dengine, p, f"NCT5{n}", "2026-01-10")
    out = due.query_due(dengine, AS_OF, "overdue", limit=2)
    assert (out["count"], len(out["items"]), out["truncated"]) == (3, 2, True)
    out = due.query_due(dengine, AS_OF, "overdue")
    assert (out["count"], len(out["items"]), out["truncated"]) == (3, 3, False)


def test_api_validates_and_returns_503_without_a_pull(dengine, monkeypatch):
    monkeypatch.setattr(due_router, "get_engine", lambda: dengine)
    app = FastAPI()
    app.include_router(due_router.router)
    client = TestClient(app)
    assert client.get("/api/due?window=bad").status_code == 422
    assert client.get("/api/due?window=overdue&as_of=2026-13-01").status_code == 422
    assert client.get("/api/due?window=overdue&limit=20001").status_code == 422
    assert client.get("/api/due?window=overdue&as_of=2026-11-26").status_code == 503
    p = pull(dengine)
    member(dengine, p, "NCT61", "2026-01-10")
    body = client.get("/api/due?window=overdue&as_of=2026-11-26&phase=phase3&lead_class=industry").json()
    assert body["count"] == 1 and body["items"][0]["nct"] == "NCT61" and body["truncated"] is False
