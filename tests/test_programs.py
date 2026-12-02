"""core_engine/programs.py（M11）：查询式、组合、留底、30 天缓存、失败不留半个结论、接口。

数据库是临时测试库 atlas_test_<随机>（夹具同 test_objects_reset.py，真库一行不碰）；官方接口是替身，不联网。"""
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

import db.session
from api.routers import objects as objects_router
from core_engine import objects, programs

NOW = datetime(2026, 12, 1, 4, tzinfo=timezone.utc)  # 北京 12-01 12:00
NCT = "NCT06387069"


class Counter:
    """官方接口替身：按药名查询式给计数，记下每次调用。"""

    def __init__(self, answers=None, default=5, fail=False):
        self.answers, self.default, self.fail, self.calls = answers or {}, default, fail, []

    def __call__(self, intr, term):
        self.calls.append((intr, term))
        if self.fail:
            raise programs.OfficialUnreachable(intr)
        return self.answers.get(intr, self.default)


def seed(eng, nct=NCT, phase=("PHASE3",), drugs=(("drug:dev_code:HMPL306", "HMPL-306 Regimen"),),
         meshes=(("condition:mesh:D015470", "Leukemia"),), posted="2024-04-26"):
    oid = f"trial:nct:{nct}"
    claims = [("trial.phase", list(phase)),
              ("trial.test_drugs", {"drugs": [{"object_id": o, "name": n} for o, n in drugs], "arm_unknown": False}),
              ("trial.conditions", [{"object_id": o, "term": t} for o, t in meshes])]
    if posted:
        claims.append(("trial.first_posted", posted))
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value) VALUES (:o, 'trial', 'nct', :n)"),
                     {"o": oid, "n": nct})
        for predicate, value in claims:
            objects.append_claim(conn, {"subject_id": oid, "predicate": predicate, "value": value, "method": "registry",
                                        "version_id": "v1", "quote": ""})


def stored(eng, nct=NCT):
    with eng.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM atlas_claims WHERE subject_id=:s AND predicate='trial.first_phase3'"),
                            {"s": f"trial:nct:{nct}"}).scalar()


def test_query_strings_follow_the_card_and_dev_codes_keep_their_hyphen():
    assert programs.drug_query("drug:dev_code:HMPL306", "HMPL-306 Regimen") == "HMPL-306"
    assert programs.drug_query("drug:dev_code:SHRA1811", "SHR-A1811 for Injection") == "SHR-A1811"
    assert programs.drug_query("drug:name:ivonescimab", "Ivonescimab Dose 1") == "ivonescimab"
    assert programs.query_term("D015470", date(2024, 4, 26)) == (
        "AREA[Phase]PHASE3 AND AREA[ConditionMeshId]D015470 AND AREA[StudyFirstPostDate]RANGE[MIN,2024-04-25]")


def test_first_one_is_suspected_and_the_claim_keeps_how_it_was_asked(engine):
    seed(engine)
    count = Counter({"HMPL-306": 0})
    out = programs.first_phase3_of(NCT, engine=engine, count=count, now=NOW)
    assert out["applicable"] and out["suspected_first"] and out["cached"] is False
    assert [(c["drug_query"], c["mesh"], c["prior_count"]) for c in out["checks"]] == [("HMPL-306", "D015470", 0)]
    assert out["checks"][0]["term"] == "Leukemia" and out["checks"][0]["query"].endswith("RANGE[MIN,2024-04-25]")
    with engine.connect() as conn:
        row = conn.execute(text("SELECT method, source_date, quote, value FROM atlas_claims WHERE predicate='trial.first_phase3'")).one()
    assert row.method == "registry" and row.source_date == date(2026, 12, 1)
    assert "query.intr=HMPL-306; query.term=AREA[Phase]PHASE3" in row.quote and row.value["suspected_first"] is True


def test_not_phase3_is_not_asked_and_not_stored(engine):
    seed(engine, phase=("PHASE2",))
    count = Counter()
    assert programs.first_phase3_of(NCT, engine=engine, count=count, now=NOW) == {
        "nct": NCT, "applicable": False, "suspected_first": False, "checks": []}
    assert count.calls == [] and stored(engine) == 0


def test_any_zero_combination_makes_it_suspected_and_all_positive_does_not(engine):
    seed(engine, drugs=(("drug:dev_code:HMPL306", "HMPL-306"), ("drug:name:carboplatin", "Carboplatin")))
    out = programs.first_phase3_of(NCT, engine=engine, count=Counter({"HMPL-306": 0}), now=NOW)
    assert out["suspected_first"] and len(out["checks"]) == 2
    out = programs.first_phase3_of(NCT, engine=engine, count=Counter(), now=NOW, force=True)
    assert out["suspected_first"] is False and stored(engine) == 2


@pytest.mark.parametrize("kw,flag", [({"meshes": ()}, "no_mesh"), ({"drugs": ()}, "no_drug"), ({"posted": None}, "no_first_posted")])
def test_missing_mesh_drug_or_first_posted_is_not_asked_but_is_kept(engine, kw, flag):
    seed(engine, **kw)
    count = Counter()
    out = programs.first_phase3_of(NCT, engine=engine, count=count, now=NOW)
    assert out[flag] is True and out["suspected_first"] is False and out["checks"] == [] and count.calls == []
    assert stored(engine) == 1


def test_more_than_40_combinations_asks_the_first_40_and_says_so(engine):
    meshes = tuple((f"condition:mesh:D{n:06d}", f"c{n}") for n in range(45))
    seed(engine, meshes=meshes)
    count = Counter()
    out = programs.first_phase3_of(NCT, engine=engine, count=count, now=NOW)
    assert out["truncated"] is True and len(count.calls) == 40


def test_a_claim_within_30_days_is_returned_and_an_older_one_is_asked_again(engine):
    seed(engine)
    count = Counter({"HMPL-306": 0})
    programs.first_phase3_of(NCT, engine=engine, count=count, now=NOW)
    again = programs.first_phase3_of(NCT, engine=engine, count=count, now=NOW + timedelta(days=30))
    assert again["cached"] is True and len(count.calls) == 1 and stored(engine) == 1
    later = programs.first_phase3_of(NCT, engine=engine, count=count, now=NOW + timedelta(days=31))
    assert later["cached"] is False and len(count.calls) == 2 and stored(engine) == 2  # 旧的还在


def test_when_the_official_interface_fails_nothing_is_written(engine):
    seed(engine, drugs=(("drug:dev_code:HMPL306", "HMPL-306"), ("drug:name:carboplatin", "Carboplatin")))
    with pytest.raises(programs.OfficialUnreachable):
        programs.first_phase3_of(NCT, engine=engine, count=Counter(fail=True), now=NOW)
    assert stored(engine) == 0
    with pytest.raises(programs.NoSuchTrial):
        programs.first_phase3_of("NCT00000000", engine=engine, count=Counter(), now=NOW)


def test_official_count_retries_three_times_and_keeps_the_interval():
    import httpx

    programs._LAST[0] = -1000.0
    waits, calls = [], []

    def handler(request):
        calls.append(request.url.params)
        return httpx.Response(503) if len(calls) < 3 else httpx.Response(200, json={"totalCount": 7})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    rules = programs.load_rules()
    clock = iter(range(0, 1000, 10)).__next__  # 每次读钟走 10 秒：间隔早已满足，只有重试等待
    n = programs.official_count("HMPL-306", "AREA[Phase]PHASE3", rules=rules, client=client, sleep=waits.append, clock=clock)
    assert n == 7 and len(calls) == 3 and waits == [2, 4]
    assert calls[0]["query.intr"] == "HMPL-306" and calls[0]["countTotal"] == "true" and calls[0]["pageSize"] == "1"


def test_route_with_readonly_off_returns_404_422_502_and_the_value(engine, monkeypatch):
    """开关关掉（只作回退）时的旧行为；默认只读的行为见 test_query_readonly.py。"""
    from config.settings import APP

    monkeypatch.setattr(APP, "ATLAS_QUERY_READONLY", False)
    monkeypatch.setattr(db.session, "get_engine", lambda: engine)
    seed(engine)
    monkeypatch.setattr(programs, "official_count", Counter({"HMPL-306": 0}))
    out = objects_router.first_phase3(NCT)
    assert out["suspected_first"] is True and [c["prior_count"] for c in out["checks"]] == [0]
    for nct, code in (("bad", 422), ("NCT00000000", 404)):
        with pytest.raises(HTTPException) as e:
            objects_router.first_phase3(nct)
        assert e.value.status_code == code
    monkeypatch.setattr(programs, "official_count", Counter(fail=True))
    seed(engine, nct="NCT00000001")
    with pytest.raises(HTTPException) as e:
        objects_router.first_phase3("NCT00000001")
    assert e.value.status_code == 502


def test_cli_batch_counts_and_refuses_without_arguments(engine, monkeypatch, capsys):
    monkeypatch.setattr(db.session, "get_engine", lambda: engine)
    monkeypatch.setattr(programs, "official_count", Counter({"HMPL-306": 0}))
    seed(engine)
    seed(engine, nct="NCT00000002", phase=("PHASE2",))
    assert programs.main(["first-phase3"]) == 2 and "refused" in capsys.readouterr().out
    assert programs.main(["first-phase3", "--all-phase3"]) == 0
    last = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (last["trials"], last["applicable"], last["checked"], last["suspected_first"], last["requests"]) == (1, 1, 1, 1, 1)
    assert programs.main(["first-phase3", NCT]) == 0  # 第二遍：30 天内，走缓存
    last = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (last["cached"], last["checked"], last["requests"]) == (1, 0, 0)
