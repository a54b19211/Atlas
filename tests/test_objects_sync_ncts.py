"""core_engine/objects.py 的 sync-ncts（M41-R7）：按登记号从 fabric 取现行版本，走原有的 sync_trials。

数据库是临时测试库 atlas_test_<随机>（同 test_objects_reset.py，真库一行不碰）；fabric 和模型都是替身，不联网。"""
import json

import httpx
import pytest
from sqlalchemy import text
from test_objects import ITEM
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import objects

REAL_CLIENT = httpx.Client


def version(nct, sponsor, vid):
    facts = {**ITEM["facts"], "trial_id": nct, "lead_sponsor": {"name": sponsor, "class": "INDUSTRY"}}
    return {**ITEM, "source_record_id": nct, "version_id": vid, "facts": facts}


VERSIONS = {"v1": version("NCT00000001", "Jiangsu HengRui Medicine Co., Ltd.", "v1"),
            "v2": version("NCT00000002", "Hutchmed Limited", "v2")}


def counts(engine):
    with engine.connect() as conn:
        return tuple(conn.execute(text(f"SELECT count(*) FROM {t}")).scalar()
                     for t in ("atlas_objects", "atlas_claims", "atlas_org_country_cache"))


def test_sync_ncts_goes_through_sync_trials_asks_the_model_only_for_sponsors_not_in_the_cache(engine):
    with engine.begin() as conn:  # 清库留下来的缓存：恒瑞有，和睿有没有
        conn.execute(text("INSERT INTO atlas_org_country_cache (name_norm, country, reason, model) "
                          "VALUES ('jiangsu hengrui medicine', 'CN', 'cached', 'm')"))
    asked = []

    def ask(name, countries):
        asked.append(name)
        return {"country": "CN", "reason": "r", "model": "m"}

    requested = []

    def current(ncts):
        requested.append(ncts)
        return {"NCT00000001": "v1", "NCT00000002": "v2"}  # NCT00000003 fabric 里没有

    def fetch(version_ids):
        return [VERSIONS[v] for v in version_ids], []

    got = objects.sync_ncts(["nct00000001", "NCT00000002", "NCT00000003", "NCT00000001"], engine=engine,
                            current=current, fetch=fetch, ask=ask)
    assert requested == [["NCT00000001", "NCT00000002", "NCT00000003"]]  # 大写、去重、保持顺序
    assert asked == ["Hutchmed Limited"]  # 缓存里有的不再问模型
    assert got["synced"] == 2 and got["not_in_fabric"] == ["NCT00000003"] and got["countries_asked"] == 1
    assert got["claims_added"] > 0 and got["requested"] == 3 and got["missing"] == [] and got["skipped"] == []
    with engine.connect() as conn:
        trials = sorted(conn.execute(text("SELECT id_value FROM atlas_objects WHERE kind='trial'")).scalars())
        sponsor = conn.execute(text("SELECT value->>'country' FROM atlas_claims WHERE predicate='org.country' "
                                    "AND subject_id='org:registry_name:jiangsu hengrui medicine'")).scalar()
    assert trials == ["NCT00000001", "NCT00000002"] and sponsor == "CN"
    before = counts(engine)
    again = objects.sync_ncts(["NCT00000001", "NCT00000002"], engine=engine, current=current, fetch=fetch, ask=ask)
    assert again["claims_added"] == 0 and again["countries_asked"] == 0 and counts(engine) == before  # 重复同步不追加


def test_sync_ncts_with_nothing_in_fabric_writes_nothing(engine):
    got = objects.sync_ncts(["NCT00000009"], engine=engine, current=lambda ncts: {},
                            fetch=lambda ids: pytest.fail("不该取版本"), ask=lambda *a: pytest.fail("不该问模型"))
    assert got["synced"] == 0 and got["not_in_fabric"] == ["NCT00000009"] and counts(engine) == (0, 0, 0)


def test_fetch_current_versions_asks_fabric_for_the_current_version_in_batches_of_100(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        ids = request.url.params.get_list("source_record_ids")
        return httpx.Response(200, json={"items": [{"source_record_id": n, "version_id": "v-" + n} for n in ids[:-1]]})

    monkeypatch.setattr(httpx, "Client", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    ncts = [f"NCT{i:08d}" for i in range(150)]
    got = objects.fetch_current_versions(ncts)
    assert [len(r.url.params.get_list("source_record_ids")) for r in seen] == [100, 50]
    params = seen[0].url.params
    assert seen[0].url.path == "/api/fabric/records" and params["source_id"] == "clinicaltrials"
    assert params["mode"] == "current" and params["is_demo"] == "false" and params["limit"] == "100" and params["cutoff"]
    assert len(got) == 148 and got["NCT00000000"] == "v-NCT00000000" and "NCT00000099" not in got  # 每批最后一个 fabric 没给


def test_cli_rejects_a_bad_number_and_exits_1_when_a_trial_is_not_in_fabric(monkeypatch, capsys):
    assert objects.main(["sync-ncts", "NCT123"]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_nct", "ncts": ["NCT123"]}
    monkeypatch.setattr(objects, "sync_ncts", lambda ncts: {"synced": 1, "not_in_fabric": [], "missing": []})
    assert objects.main(["sync-ncts", "NCT06387069", "nct06057922"]) == 0
    monkeypatch.setattr(objects, "sync_ncts", lambda ncts: {"synced": 1, "not_in_fabric": ["NCT06387069"], "missing": []})
    assert objects.main(["sync-ncts", "NCT06387069"]) == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["not_in_fabric"] == ["NCT06387069"]


def test_old_claims_without_a_date_get_a_dated_copy_once_and_the_api_shows_the_new_fields(engine):
    from pathlib import Path

    with engine.begin() as conn:  # get_trial 要读申办方表（M7-R7）
        conn.exec_driver_sql((Path(__file__).resolve().parents[1] / "migration" / "versions" / "V021__sponsors.sql").read_text(encoding="utf-8"))
    item = {**VERSIONS["v1"], "source_published_at": {"value": "2024-04-26", "meaning": "registry_first_posted"},
            "source_updated_at": {"value": "2026-11-24", "meaning": "registry_update_posted"},
            "facts": {**VERSIONS["v1"]["facts"], "conditions": ["Foo"],
                      "condition_mesh": [{"id": "D000001", "term": "Foo Disease"}],
                      "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": ["Drug: SHR-1316"]}]}}
    fetch = lambda ids: ([item], [])  # noqa: E731
    ask = lambda name, countries: {"country": "CN", "reason": "r", "model": "m"}  # noqa: E731
    with engine.begin() as conn:  # M10 以前存下的旧行：没有日期
        conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value) VALUES "
                          "('trial:nct:NCT00000001', 'trial', 'nct', 'NCT00000001')"))
        conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES "
                          "('trial:nct:NCT00000001', 'trial.status', '\"RECRUITING\"', 'registry')"))
    first = objects.sync_trials(["v1"], engine=engine, fetch=fetch, ask=ask)
    again = objects.sync_trials(["v1"], engine=engine, fetch=fetch, ask=ask)
    assert first["items"][0]["claims_added"] > 0 and again["items"][0]["claims_added"] == 0  # 补过日期以后不再追加
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT predicate, source_date, event_date FROM atlas_claims WHERE subject_id='trial:nct:NCT00000001' "
                                 "AND predicate IN ('trial.status', 'trial.first_posted') ORDER BY claim_id")).all()
        model = conn.execute(text("SELECT count(*) FROM atlas_claims WHERE predicate='org.country' AND source_date IS NOT NULL")).scalar()
        kinds = sorted(conn.execute(text("SELECT kind FROM atlas_objects WHERE kind IN ('condition') ")).scalars())
    assert [r.predicate for r in rows] == ["trial.status", "trial.status", "trial.first_posted"]  # 旧行还在，补了一行带日期的
    assert rows[0].source_date is None and str(rows[1].source_date) == "2026-11-24" and str(rows[2].event_date) == "2024-04-26"
    assert model == 0 and kinds == ["condition"]  # 模型判的国家没有日期
    t = objects.get_trial("NCT00000001", engine=engine)
    assert [d["object_id"] for d in t["test_drugs"]] == ["drug:dev_code:SHR1316"]
    assert [c["object_id"] for c in t["conditions"]] == ["condition:mesh:D000001"] and t["first_posted"] == "2024-04-26"
