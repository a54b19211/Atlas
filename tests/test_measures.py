"""core_engine/measures.py（M14）：关键词整词、成员写法、季度、量的口径、写表（临时库）、接口。

数据库是临时测试库 atlas_test_<随机>（同 test_sponsors.py，真库一行不碰）；不联网。"""
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

import db.session
from core_engine import census, measures

VERSIONS = Path(__file__).resolve().parents[1] / "migration" / "versions"
TRACKS = Path(__file__).resolve().parents[1] / "ontology" / "tracks.json"
CART = {"intr_keywords_any": ["car-t", "car t", "chimeric antigen receptor"], "cond_mesh_any": ["D001327"],
        "cond_keywords_any": ["lupus", "autoimmune"]}


def row(nct="NCT1", title="", interventions=(), conditions=(), mesh=(), ancestors=(), sponsor="acme", posted=date(2024, 5, 1),
        collaborators=(), arm_drugs=(), cn_states=(), lead_class="INDUSTRY"):
    return {"nct": nct, "title": title, "interventions": list(interventions), "conditions": list(conditions),
            "mesh_ids": list(mesh), "mesh_ancestors": list(ancestors), "lead_sponsor_norm": sponsor, "lead_sponsor": sponsor.title(),
            "first_posted": posted, "collaborators": list(collaborators), "arm_drugs": list(arm_drugs),
            "cn_states": list(cn_states), "lead_class": lead_class}


def sponsor(country="CN", cls="INDUSTRY", needs_review=False, reviewed=None):
    return {"country": country, "lead_class": cls, "needs_review": needs_review, "reviewed_country": reviewed}


def test_keywords_match_whole_words_only():
    hit = lambda text_, kws: measures.kw_hit(text_.lower(), kws)  # noqa: E731
    assert not hit("until the end", ["til"]) and hit("til therapy", ["til"])
    assert hit("anti-cd19 CAR T cells", ["car t"]) and hit("CAR-T cells", ["car-t"]) and not hit("scar tissue", ["car t"])
    assert not hit('["car", "t cells"]'.replace('", "', " | "), ["car t"])  # 两个干预名拼起来不当成一个词组


def test_member_conditions_and_or_unrestricted():
    car = row(title="CAR-T for lupus", interventions=["CAR-T cells"], conditions=["Lupus Nephritis"])
    assert measures.is_member(car, CART)
    assert measures.is_member(row(interventions=["CAR-T"], conditions=["x"], ancestors=["D001327"]), CART)  # MeSH 走上级
    assert not measures.is_member(row(interventions=["CAR-T"], conditions=["lymphoma"]), CART)          # 适应症不符
    assert not measures.is_member(row(interventions=["aspirin"], conditions=["lupus"]), CART)           # 干预不符：且
    assert measures.is_member(row(), {})                                                                 # 都不写：不限制
    assert measures.is_member(row(interventions=["CAR-T"]), {"intr_keywords_any": ["car-t"]})            # 只写干预
    assert measures.is_member(row(conditions=["Lupus"]), {"cond_keywords_any": ["lupus"]})               # 只写适应症


def test_quarters_and_last_ended_period():
    assert measures.period_of(date(2026, 9, 30)) == "2026Q3" and measures.period_of(date(2026, 10, 1)) == "2026Q4"
    assert measures.last_ended_period(date(2026, 11, 28)) == "2026Q3"
    assert measures.last_ended_period(date(2027, 1, 3)) == "2026Q4"
    assert measures.periods_between("2020Q1", "2021Q2")[:2] == ["2020Q1", "2020Q2"] and len(measures.periods_between("2020Q1", "2026Q3")) == 27


def tracks_cfg():
    return [{"id": "cart", "version": "cart.1", "member": measures.load_tracks()["tracks"][0]["member"]},
            {"id": "all", "version": "all.1", "member": {}, "role": "control"}]


def test_measures_scope_classes_and_share():
    sponsors = {"acme": sponsor(), "univ": sponsor(cls="OTHER"), "us": sponsor("US"), "fixed": sponsor("US", reviewed="CN"),
                "flagged": sponsor(needs_review=True)}
    members = [row("N1", interventions=["CAR-T"], conditions=["Lupus"], sponsor="acme", cn_states=["Jiangsu"], arm_drugs=["HMPL-306 Regimen", "Placebo"],
                   collaborators=[{"name": "Pharma Co Ltd", "class": "INDUSTRY"}, {"name": "Hosp", "class": "OTHER"}]),
               row("N2", interventions=["CAR-T"], conditions=["Lupus"], sponsor="univ", arm_drugs=["hmpl-306"]),
               row("N3", interventions=["CAR-T"], conditions=["Lupus"], sponsor="us"),        # 外国申办方：不数
               row("N4", interventions=["CAR-T"], conditions=["Lupus"], sponsor="fixed"),     # 复核成中国：数
               row("N5", interventions=["CAR-T"], conditions=["Lupus"], sponsor="flagged"),   # 待复核：不数
               row("N6", sponsor="acme", posted=date(2024, 7, 1)),                            # 下一季，不在赛道里
               row("N7", sponsor="acme", posted=date(2026, 10, 2)),                           # 未结束的季度：不进
               row("N8", sponsor="nobody")]                                                   # 申办方表里没有：不数
    out = measures.build_measures(members, sponsors, tracks_cfg(), "2026Q3")
    q = out["cart"]["2024Q2"]
    assert q["members"] == ["N1", "N2", "N4"] and q["trials"] == 3 and q["sponsors"] == 3
    assert q["sponsors_industry"] == 2 and q["sponsors_other"] == 1 and q["sponsors"] == q["sponsors_industry"] + q["sponsors_other"]
    assert q["industry_involved"] == 3 and q["jiangsu_site_trials"] == 1
    assert q["products"] == 1  # HMPL-306 两种写法是同一个代号，placebo 不算
    assert out["all"]["2024Q2"]["trials"] == 3 and q["share"] == 1.0
    assert out["all"]["2024Q3"]["trials"] == 1 and out["cart"]["2024Q3"]["trials"] == 0 and out["cart"]["2024Q3"]["members"] == []
    assert "2026Q4" not in out["all"] and out["all"]["2020Q1"]["trials"] == 0 and out["all"]["2020Q1"]["share"] == 0


def test_tracks_file_is_valid_and_bad_keys_are_refused(tmp_path):
    cfg = measures.load_tracks()
    assert sorted(t["id"] for t in cfg["tracks"]) == ["all_cn_drug", "autoimmune_cart"] and all(t["why"] for t in cfg["tracks"])
    bad = tmp_path / "t.json"
    doc = json.loads(TRACKS.read_text(encoding="utf-8"))
    doc["tracks"][0]["member"]["intr_keyword_any"] = ["x"]
    bad.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(measures.TracksFileError):
        measures.load_tracks(bad)
    doc = json.loads(TRACKS.read_text(encoding="utf-8"))
    del doc["tracks"][1]["role"]
    bad.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(measures.TracksFileError):  # 没有对照序列
        measures.load_tracks(bad)


@pytest.fixture
def meng(engine):  # noqa: F811
    with engine.begin() as conn:
        for v in ("V020__census.sql", "V021__sponsors.sql", "V028__sponsors_first_pull.sql", "V038__measures.sql", "V039__regions.sql"):
            conn.exec_driver_sql((VERSIONS / v).read_text(encoding="utf-8"))
        for name, country, cls in (("acme", "CN", "INDUSTRY"), ("univ", "CN", "OTHER"), ("pfizer", "US", "INDUSTRY")):
            conn.execute(text("INSERT INTO atlas_sponsors (name_norm, name, lead_class, country, country_method) VALUES (:n, :n, :c, :k, 'model')"),
                         {"n": name, "c": cls, "k": country})
    return engine


def snapshot(eng, trials):
    cfg = {"id": "cn_drug_trials", "version": "c1", "query": "q"}
    members = []
    for t in trials:
        m = {c: None for c in census.MEMBER_COLUMNS}
        m.update({c: [] for c in census.JSON_COLUMNS})
        m.update(nct=t["nct"], title=t["title"], first_posted=t["first_posted"], lead_sponsor=t["lead_sponsor"],
                 lead_sponsor_norm=t["lead_sponsor_norm"], lead_class=t["lead_class"], interventions=t["interventions"],
                 conditions=t["conditions"], arm_drugs=t["arm_drugs"], cn_states=t["cn_states"], collaborators=t["collaborators"],
                 mesh_ids=t["mesh_ids"], mesh_ancestors=t["mesh_ancestors"])
        members.append(m)
    return census._write_snapshot(eng, cfg, datetime(2026, 11, 28, 1, tzinfo=timezone.utc), len(members), True, members)


TRIALS = [row("NCT01", interventions=["CAR-T"], conditions=["Lupus"], sponsor="acme", arm_drugs=["XYZ-123"]),
          row("NCT02", interventions=["CAR-T"], conditions=["Lupus"], sponsor="univ"),
          row("NCT03", interventions=["CAR-T"], conditions=["Lupus"], sponsor="pfizer"),
          row("NCT04", interventions=["x"], conditions=["y"], sponsor="acme", posted=date(2025, 2, 1))]


def test_compute_writes_ledger_replaces_same_pull_and_keeps_old_pulls(meng):
    pull1 = snapshot(meng, TRIALS)
    result = measures.compute(engine=meng)
    assert result["pull_id"] == pull1 and result["last_period"] == "2026Q3" and result["periods"] == 27 and result["rows"] == 2 * 8 * 27
    with meng.connect() as c:
        bad = c.execute(text("SELECT count(*) FROM atlas_measures WHERE track_id='autoimmune_cart' AND measure='trials' "
                             "AND value <> jsonb_array_length(members)")).scalar()
        inner = c.execute(text("SELECT count(*) FROM atlas_measures WHERE measure <> 'trials' AND members IS NOT NULL")).scalar()
        s = c.execute(text("SELECT a.value = b.value + o.value FROM atlas_measures a JOIN atlas_measures b USING (track_id, period, pull_id) "
                           "JOIN atlas_measures o USING (track_id, period, pull_id) WHERE a.track_id='autoimmune_cart' AND a.period='2024Q2' "
                           "AND a.measure='sponsors' AND b.measure='sponsors_industry' AND o.measure='sponsors_other'")).scalar()
    assert (bad, inner, s) == (0, 0, True)
    measures.compute(engine=meng)  # 同一份快照重跑：替换，不翻倍
    with meng.connect() as c:
        assert c.execute(text("SELECT count(*) FROM atlas_measures")).scalar() == 2 * 8 * 27
    pull2 = snapshot(meng, TRIALS[:1])
    measures.compute(engine=meng)  # 新快照：新增一批，旧的留着
    with meng.connect() as c:
        assert c.execute(text("SELECT count(DISTINCT pull_id) FROM atlas_measures")).scalar() == 2
    latest = measures.series("autoimmune_cart", "trials", "2024Q2", engine=meng)
    assert latest["pull_id"] == pull2 and [p for p in latest["points"] if p["period"] == "2024Q2"][0]["value"] == 1
    assert measures.series("autoimmune_cart", "share", "2024Q2", engine=meng)["points"][0]["value"] == 1.0
    assert measures.members_of("autoimmune_cart", "2024Q2", engine=meng)["members"][0]["nct"] == "NCT01"


def test_compute_without_ok_pull_reports_it(meng):
    with pytest.raises(LookupError):
        measures.compute(engine=meng)


def test_api_series_members_and_errors(meng, monkeypatch):
    from fastapi.testclient import TestClient

    from api.main import app

    snapshot(meng, TRIALS)
    monkeypatch.setattr(db.session, "get_engine", lambda: meng)
    client = TestClient(app)
    assert client.get("/api/tracks/autoimmune_cart/series?measure=trials").status_code == 404  # 还没算过
    measures.compute(engine=meng)
    body = client.get("/api/tracks/autoimmune_cart/series?measure=trials&from=2024Q2").json()
    assert body["points"][0] == {"period": "2024Q2", "value": 2} and body["pull_id"] and body["track_version"] == "autoimmune_cart.1"
    assert client.get("/api/tracks/nope/series").status_code == 404
    assert client.get("/api/tracks/autoimmune_cart/series?measure=bogus").status_code == 400
    assert client.get("/api/tracks/autoimmune_cart/members").status_code == 422  # period 必填
    mem = client.get("/api/tracks/autoimmune_cart/members?period=2024Q2").json()["members"]
    assert [m["nct"] for m in mem] == ["NCT01", "NCT02"] and mem[0]["arm_drugs"] == ["XYZ-123"]
    listing = client.get("/api/tracks").json()["tracks"]
    assert {t["id"]: t["last_period"] for t in listing} == {"autoimmune_cart": "2026Q3", "all_cn_drug": "2026Q3"}
