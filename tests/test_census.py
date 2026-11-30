"""core_engine/census.py（M6）：筛选和转成员行、翻页、对账、取一份快照、状态命令。

数据库是临时测试库 atlas_test_<随机>（同 test_objects_reset.py，真库一行不碰，V020 在 V019 之后建）；fabric 和官方接口都是替身，不联网。"""
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import census

REAL_CLIENT = httpx.Client
V020 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V020__census.sql"
CFG = census.load_census("cn_drug_trials")
FILTERS = CFG["filters"]


def item(nct="NCT06387069", **over):
    """按 NCT06387069 在 fabric 现行版本上的样子（11-28 核过）做的版本条目。"""
    facts = {
        "trial_id": nct, "study_type": "INTERVENTIONAL", "status": "RECRUITING", "phase": ["PHASE3"],
        "conditions": ["Acute Myeloid Leukemia"], "enrollment": 316, "enrollment_type": "ESTIMATED",
        "primary_completion_date": "2031-09", "primary_completion_date_type": "ESTIMATED",
        "lead_sponsor": {"name": "Hutchmed Limited", "class": "INDUSTRY"},
        "interventions": [{"name": "HMPL-306 Regimen", "type": "DRUG"}, {"name": "Salvage Chemotherapy Regimen", "type": "DRUG"}],
        "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": ["Drug: HMPL-306 Regimen"]},
                       {"type": "ACTIVE_COMPARATOR", "interventionNames": ["Drug: Salvage Chemotherapy Regimen"]}],
        "locations": [{"country": "China", "state": "Anhui"}, {"country": "China", "state": "Jiangsu"},
                      {"country": "China", "state": "Jiangsu"}, {"country": "United States", "state": "Texas"}],
        "condition_mesh": [{"id": "D015470", "term": "Leukemia, Myeloid, Acute"}],
        "condition_mesh_ancestors": [{"id": "D007951"}, {"id": "D007938"}],
        "design_info": {"allocation": "RANDOMIZED"},
    }
    facts.update(over.pop("facts", {}))
    raw = {"protocolSection": {"sponsorCollaboratorsModule": {"collaborators": [{"name": "Co A", "class": "OTHER", "x": 1}]}}}
    base = {"source_record_id": nct, "title": "A Study of HMPL-306", "facts": facts, "raw_content": json.dumps(raw),
            "source_published_at": {"value": "2024-04-26"}, "source_updated_at": {"value": "2026-11-24"}}
    return {**base, **over}


def test_in_census_follows_the_four_rules_of_the_census():
    no_site = {"facts": {"locations": []}}
    cases = [
        (item(), True),
        (item(facts={"study_type": "OBSERVATIONAL"}), False),
        (item(facts={"interventions": [{"type": "DEVICE", "name": "x"}]}), False),
        (item(facts={"interventions": [{"type": "COMBINATION_PRODUCT", "name": "x"}]}), False),
        (item(facts={"interventions": [{"type": "biological", "name": "x"}]}), True),
        (item(source_published_at={"value": "2019-12-31"}), False),
        (item(source_published_at={"value": "2020-01-01"}), True),
        (item(source_published_at=None), False),
        (item(facts={"locations": [{"country": "United States"}]}), False),
        (item(facts={"locations": [{"country": "Hong Kong"}]}), True),
        (item(facts={"locations": [{"country": "Taiwan"}]}), False),
        (item(**no_site), True),  # 还没登记试验点
    ]
    for it, expected in cases:
        assert census.in_census(it, FILTERS) is expected, it["facts"]


def test_member_from_item_matches_what_the_card_expects_for_nct06387069():
    m = census.member_from_item(item())
    assert (m["nct"], m["lead_sponsor"], m["lead_class"], m["lead_sponsor_norm"]) == ("NCT06387069", "Hutchmed Limited", "INDUSTRY", "hutchmed")
    assert m["phases"] == ["PHASE3"] and str(m["first_posted"]) == "2024-04-26" and str(m["last_update_posted"]) == "2026-11-24"
    assert "D015470" in m["mesh_ids"] and m["mesh_ancestors"] == ["D007951", "D007938"]
    assert m["cn_states"] == ["Anhui", "Jiangsu"] and m["countries"] == ["China", "United States"]
    assert isinstance(m["cn_cities"], list)  # M32：中国试验点城市（没有 city 的试验是空列表）
    assert m["arm_drugs"] == ["HMPL-306 Regimen"]  # 只要试验组的臂，去掉冒号前的类型
    assert m["collaborators"] == [{"name": "Co A", "class": "OTHER"}]  # 来自 raw_content（字符串）
    assert m["primary_completion"] == "2031-09" and m["enrollment"] == 316 and m["allocation"] == "RANDOMIZED"
    assert m["intervention_types"] == ["DRUG"] and len(m["interventions"]) == 2
    assert census.member_from_item(item(raw_content="not json"))["collaborators"] == []


def test_reconcile_ok_needs_total_no_duplicates_and_within_one_percent():
    assert census.reconcile_ok(1000, 1010, 0, 0.01) and census.reconcile_ok(1000, 990, 0, 0.01)
    assert not census.reconcile_ok(1000, 1011, 0, 0.01) and not census.reconcile_ok(1000, None, 0, 0.01)
    assert not census.reconcile_ok(1000, 1000, 1, 0.01) and not census.reconcile_ok(0, 0, 0, 0.01)


def test_iter_fabric_records_follows_the_cursor_to_the_end_and_retries_a_failed_page():
    seen, fail = [], {"n": 1}

    def handler(request):
        seen.append(dict(request.url.params))
        if "cursor" in request.url.params and fail["n"]:
            fail["n"] -= 1
            return httpx.Response(503)
        cursor = request.url.params.get("cursor")
        return httpx.Response(200, json={"items": [{"i": cursor or "p1"}], "next_cursor": None if cursor else "c1"})

    client = REAL_CLIENT(base_url="http://fabric", transport=httpx.MockTransport(handler))
    got = list(census.iter_fabric_records("2026-11-28T00:00:00+00:00", client=client, sleep=lambda s: None))
    assert got == [{"i": "p1"}, {"i": "c1"}] and len(seen) == 3  # 第二页失败一次后重试成功
    p = seen[0]
    assert p["source_id"] == "clinicaltrials" and p["mode"] == "current" and p["is_demo"] == "false"
    assert p["limit"] == "100" and p["cutoff"] == "2026-11-28T00:00:00+00:00" and "cursor" not in p


@pytest.fixture
def cengine(engine):  # noqa: F811
    with engine.begin() as conn:
        conn.exec_driver_sql(V020.read_text(encoding="utf-8"))
        conn.exec_driver_sql("ALTER TABLE atlas_census_members ADD COLUMN IF NOT EXISTS cn_cities JSONB NOT NULL DEFAULT '[]'::jsonb")  # V039（M32）
    return engine


def run_pull(engine, items, total):
    return census.pull("cn_drug_trials", engine=engine, records=lambda cutoff: iter(items),
                       official_total=lambda cfg: total)


def test_pull_writes_a_full_snapshot_keeps_the_old_one_and_marks_a_bad_reconcile_false(cengine):
    items = [item("NCT00000001"), item("NCT00000002"), item("NCT00000003", facts={"study_type": "OBSERVATIONAL"}),
             item("NCT00000004", facts={"locations": [{"country": "France"}]})]  # 后两条筛掉
    first = run_pull(cengine, items, total=2)
    assert first["ok"] and first["rows"] == 2 and first["fabric_scanned"] == 4 and first["duplicates"] == 0
    second = run_pull(cengine, items[:2] + [item("NCT00000005")], total=1)  # 3 条对 1：差得远
    assert not second["ok"] and second["rows"] == 3 and second["pull_id"] > first["pull_id"]
    no_total = run_pull(cengine, items[:2], total=None)
    assert not no_total["ok"]
    dup = run_pull(cengine, [item("NCT00000001"), item("NCT00000001")], total=1)
    assert not dup["ok"] and dup["rows"] == 1 and dup["duplicates"] == 1
    with cengine.connect() as conn:
        per_pull = dict(conn.execute(text("SELECT pull_id, count(*) FROM atlas_census_members GROUP BY 1")).all())
        row = conn.execute(text("SELECT census_version, rows, total_reported, ok, finished_at IS NOT NULL FROM atlas_census_pulls "
                                "WHERE pull_id=:p"), {"p": first["pull_id"]}).one()
        m = conn.execute(text("SELECT lead_sponsor, first_posted::text, phases::text, mesh_ids ? 'D015470', cn_states ? 'Jiangsu', "
                              "arm_drugs::text FROM atlas_census_members WHERE nct='NCT00000001' AND pull_id=:p"),
                         {"p": first["pull_id"]}).one()
        assert conn.execute(text("SELECT count(*) FROM atlas_objects")).scalar() == 0  # R5：不建对象
    assert per_pull == {first["pull_id"]: 2, second["pull_id"]: 3, no_total["pull_id"]: 2, dup["pull_id"]: 1}  # 旧快照保留
    assert tuple(row) == (CFG["version"], 2, 2, True, True)
    assert tuple(m) == ("Hutchmed Limited", "2024-04-26", '["PHASE3"]', True, True, '["HMPL-306 Regimen"]')


def test_status_and_pulls_list_show_the_latest_snapshot_and_a_failed_fetch_writes_nothing(cengine, monkeypatch, capsys):
    run_pull(cengine, [item("NCT00000001")], total=1)
    latest = run_pull(cengine, [item("NCT00000001"), item("NCT00000002")], total=2)

    def broken(cutoff):
        yield item("NCT00000009")
        raise httpx.ConnectError("boom")

    with pytest.raises(httpx.ConnectError):
        census.pull("cn_drug_trials", engine=cengine, records=broken, official_total=lambda cfg: 1)
    with cengine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_census_pulls")).scalar() == 2  # 取数出错不留半份

    pulls = census.list_pulls("cn_drug_trials", 20, engine=cengine)
    assert [p["pull_id"] for p in pulls] == [latest["pull_id"], latest["pull_id"] - 1]
    assert census.list_pulls("other", 20, engine=cengine) == []
    monkeypatch.setattr(census, "list_pulls", lambda cid, limit: pulls[:limit])
    assert census.main(["status", "cn_drug_trials"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["rows"] == 2
    assert census.main(["status", "nope"]) == 2
    monkeypatch.setattr(census, "list_pulls", lambda cid, limit: [])
    assert census.main(["status", "cn_drug_trials"]) == 1
