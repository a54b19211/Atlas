"""查询类接口纯只读（12-02）：首个三期的查询不联网、不写库，没缓存答"覆盖不全"；旧消歧的 GET 流关掉。

不连库：引擎是替身，只记下执行了什么；联网、写说法、真引擎都换成一碰就报错的替身。"""
import asyncio
from datetime import date, datetime, timezone

import httpx
import pytest
from fastapi import HTTPException

import db.session
from api.routers import objects as objects_router
from config.settings import APP, _AppSettings
from core_engine import objects, programs

NOW = datetime(2026, 12, 2, 4, tzinfo=timezone.utc)  # 北京 12-02 12:00
NCT = "NCT06387069"
RULES = {"version": "t", "phase": "PHASE3", "cache_days": 30}
CACHED = {"applicable": True, "suspected_first": True, "checks": [{"drug_query": "HMPL-306", "mesh": "D015470", "prior_count": 0}],
          "first_posted": "2024-04-26"}


class FakeConn:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        self.log.append(str(statement))

    def rollback(self):
        self.log.append("ROLLBACK")

    def commit(self):  # 只读查询不该提交
        raise AssertionError("只读查询提交了事务")


class FakeEngine:
    def __init__(self):
        self.log = []

    def connect(self):
        return FakeConn(self.log)

    def begin(self):
        raise AssertionError("只读查询开了写事务")


def state(phase=("PHASE3",), claim=None):
    return {"trial.phase": {"value": list(phase)}, "trial.first_posted": {"value": "2024-04-26"},
            "trial.test_drugs": None, "trial.conditions": None, programs.PREDICATE: claim}


@pytest.fixture
def no_side_effects(monkeypatch):
    """联网、写说法、真引擎：一碰就报错。"""
    def refuse(*a, **k):
        raise AssertionError("查询联网或写库了")

    monkeypatch.setattr(programs, "official_count", refuse)
    monkeypatch.setattr(programs, "first_phase3_of", refuse)
    monkeypatch.setattr(objects, "append_claim", refuse)
    monkeypatch.setattr(httpx, "Client", refuse)
    monkeypatch.setattr(db.session, "get_engine", refuse)


def run(monkeypatch, st, engine=None):
    engine = engine or FakeEngine()
    monkeypatch.setattr(programs, "_state", lambda conn, oid: st)
    return programs.first_phase3_cached(NCT.lower(), engine=engine, now=NOW, rules=RULES), engine


def test_switch_is_on_unless_turned_off(monkeypatch):
    monkeypatch.delenv("ATLAS_QUERY_READONLY", raising=False)
    assert _AppSettings().ATLAS_QUERY_READONLY is True
    monkeypatch.setenv("ATLAS_QUERY_READONLY", "false")
    assert _AppSettings().ATLAS_QUERY_READONLY is False


def test_a_claim_within_30_days_is_returned_as_normal_in_a_read_only_transaction(monkeypatch, no_side_effects):
    out, engine = run(monkeypatch, state(claim={"value": CACHED, "source_date": date(2026, 11, 3)}))
    assert out["status"] == "正常" and out["cached"] is True and out["suspected_first"] is True and out["nct"] == NCT
    assert engine.log == ["SET TRANSACTION READ ONLY", "ROLLBACK"]  # 不加锁、不写、不提交


@pytest.mark.parametrize("claim, said", [(None, "从没查过"), ({"value": CACHED, "source_date": date(2026, 11, 1)}, "2026-11-01")])
def test_no_claim_or_an_old_one_is_coverage_incomplete_and_nothing_is_fetched(monkeypatch, no_side_effects, claim, said):
    out, engine = run(monkeypatch, state(claim=claim))
    assert out["status"] == "覆盖不全" and out["suspected_first"] is None and out["checks"] == [] and out["cached"] is False
    assert said in out["missing"] and "不联网" in out["missing"]
    assert out["fill"] == f"scripts/atlas.sh run core_engine.programs first-phase3 {NCT}"
    assert out["last_checked"] == (claim and "2026-11-01")
    assert engine.log == ["SET TRANSACTION READ ONLY", "ROLLBACK"]


def test_not_phase3_is_normal_and_not_applicable(monkeypatch, no_side_effects):
    out, _ = run(monkeypatch, state(phase=("PHASE2",)))
    assert (out["status"], out["applicable"], out["suspected_first"]) == ("正常", False, False)


def test_unknown_trial_raises(monkeypatch, no_side_effects):
    with pytest.raises(programs.NoSuchTrial):
        run(monkeypatch, None)


def test_route_is_read_only_by_default(monkeypatch, no_side_effects):
    engine = FakeEngine()
    monkeypatch.setattr(APP, "ATLAS_QUERY_READONLY", True)
    monkeypatch.setattr(db.session, "get_engine", lambda: engine)
    monkeypatch.setattr(programs, "load_rules", lambda: RULES)
    monkeypatch.setattr(programs, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    st = {"v": state(claim={"value": CACHED, "source_date": date(2026, 11, 20)})}
    monkeypatch.setattr(programs, "_state", lambda conn, oid: st["v"])

    assert objects_router.first_phase3(NCT)["status"] == "正常"

    st["v"] = state()
    with pytest.raises(HTTPException) as e:
        objects_router.first_phase3(NCT)
    assert e.value.status_code == 503 and e.value.detail["status"] == "覆盖不全" and "fill" in e.value.detail

    st["v"] = None
    with pytest.raises(HTTPException) as e:
        objects_router.first_phase3(NCT)
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        objects_router.first_phase3("bad")
    assert e.value.status_code == 422
    assert "BEGIN" not in " ".join(engine.log).upper() and all("INSERT" not in s.upper() for s in engine.log)


def test_route_with_switch_off_goes_back_to_the_old_path(monkeypatch):
    calls = []
    monkeypatch.setattr(APP, "ATLAS_QUERY_READONLY", False)
    monkeypatch.setattr(programs, "first_phase3_cached", lambda nct: pytest.fail("开关关了不该走只读"))
    monkeypatch.setattr(programs, "first_phase3_of", lambda nct: calls.append(nct) or {"nct": nct})
    assert objects_router.first_phase3(NCT) == {"nct": NCT} and calls == [NCT]


def test_legacy_merge_stream_get_is_refused_before_touching_anything(monkeypatch):
    agent = pytest.importorskip("api.routers.agent")
    monkeypatch.setattr(APP, "ATLAS_QUERY_READONLY", True)
    monkeypatch.setattr(agent, "get_session", lambda: pytest.fail("只读时不该开会话"))
    monkeypatch.setattr(agent, "get_agent_runner", lambda: pytest.fail("只读时不该起消歧"))
    with pytest.raises(HTTPException) as e:
        asyncio.run(agent.stream_entity_merge(1))
    assert e.value.status_code == 403
