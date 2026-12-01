"""core_engine/global_trials.py（M53）：范围、写什么不写什么、可重复、闸和上限、普查盘标记、增量，
以及关键回归：写进全球申办方以后重算申办方表，不问模型，行数不变。

数据库是临时测试库 atlas_test_<随机>（同 test_sponsors.py；V019、V022、V020、V021、V028、V030 依次建，真库一行不碰）；
fabric 是替身（取页函数），不联网，不读真 fabric。"""
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)
from test_sponsors import Model, seed as seed_census

from core_engine import census, global_trials as gt

VERSIONS = Path(__file__).resolve().parents[1] / "migration" / "versions"


@pytest.fixture(autouse=True)
def stub_model(monkeypatch):
    """全球申办方现在也问模型（M53-R5 11-30 裁定）：测试里统一用替身，不连真模型。"""
    monkeypatch.setattr(census, "ask_country", Model())


@pytest.fixture
def gengine(engine):  # noqa: F811
    with engine.begin() as conn:
        for v in ("V020__census.sql", "V021__sponsors.sql", "V028__sponsors_first_pull.sql", "V065__sponsor_review_kind.sql", "V030__global_trials.sql"):
            conn.exec_driver_sql((VERSIONS / v).read_text(encoding="utf-8"))
    return engine


@pytest.fixture
def cfg(tmp_path):
    c = gt.load_config()
    c.update(quiet_hold_file=str(tmp_path / "hold"), page_interval_seconds=0, stage_batch=2, hold_check_every_pages=2,
             page_limit=2)
    return c


def item(nct, seq=1, vid=None, sponsor="Acme Bio Ltd", cls="INDUSTRY", types=("DRUG",), study="INTERVENTIONAL",
         arm="Drug: SHR-A1811 for Injection", updated="2026-01-02"):
    ivs = [{"type": t, "name": (arm.split(": ", 1)[1] if t == "DRUG" else f"{t} thing")} for t in types]
    ivs.append({"type": "DRUG", "name": "Comparator Pill"}) if "DRUG" in types else None
    return {"source_id": "clinicaltrials", "source_record_id": nct, "version_id": vid or f"v-{nct}-{seq}", "published_seq": seq,
            "title": "t " + nct, "source_published_at": {"value": "2024-04-26", "meaning": "registry_first_posted"},
            "source_updated_at": {"value": updated},
            "facts": {"trial_id": nct, "official_title": "title " + nct, "study_type": study, "phase": ["PHASE3"],
                      "status": "RECRUITING", "lead_sponsor": {"name": sponsor, "class": cls}, "interventions": ivs,
                      "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": [arm]},
                                     {"type": "ACTIVE_COMPARATOR", "interventionNames": ["Drug: Comparator Pill"]}],
                      "condition_mesh": [{"id": "D015470", "term": "Leukemia"}],
                      "condition_mesh_ancestors": [{"id": "D007938", "term": "Leukemic Disorders"}],
                      "conditions": ["AML"], "locations": [{"country": "China", "state": "Jiangsu"}]}}


class Fabric:
    """替身：/records 按页给；/changes 按序号给；记每次请求。"""

    def __init__(self, pages=(), changes=(), on_page=None):
        self.pages, self.changes, self.calls, self.on_page = list(pages), list(changes), [], on_page

    def __call__(self, path, params):
        self.calls.append((path, dict(params)))
        if path.endswith("/records"):
            i = int(params["cursor"][1:]) if params.get("cursor") else 0
            if self.on_page:
                self.on_page(i)
            nxt = f"c{i + 1}" if i + 1 < len(self.pages) else None
            return {"items": self.pages[i], "next_cursor": nxt, "coverage": {"max_seq": 500}}
        after, n = params["after"], params["limit"]
        rows = [x for x in self.changes if x["published_seq"] > after]
        page = rows[:n]
        return {"items": page, "next_after": page[-1]["published_seq"] if len(rows) > n else 500, "max_seq": 500}


def claims_of(eng, nct):
    with eng.begin() as conn:
        return [(r.predicate, r.value) for r in conn.execute(text(
            "SELECT predicate, value FROM atlas_claims WHERE subject_id = :s ORDER BY claim_id"), {"s": f"trial:nct:{nct}"})]


def test_scope_is_interventional_with_drug_biological_or_genetic_and_counts_combination_only(cfg):
    ok = lambda **kw: gt.classify(item("NCT00000001", **kw), cfg)  # noqa: E731
    assert ok() == "in" and ok(types=("BIOLOGICAL",)) == "in" and ok(types=("GENETIC",)) == "in"
    assert ok(types=("DEVICE",)) == "no_drug_type" and ok(types=("COMBINATION_PRODUCT",)) == "no_drug_type"
    assert ok(study="OBSERVATIONAL") == "not_interventional"
    assert gt.classify(item("XYZ"), cfg) == "bad_nct"
    c = gt._new_counters()
    gt._count_item(c, item("NCT00000001", types=("COMBINATION_PRODUCT",)), "no_drug_type")
    gt._count_item(c, item("NCT00000002", types=("DEVICE",)), "no_drug_type")
    assert c["combination_only"] == 1 and c["out_of_scope"]["no_drug_type"] == 2


def test_scan_stages_in_scope_and_apply_writes_only_what_the_card_asks_and_is_repeatable(gengine, cfg):
    pages = [[item("NCT00000001"), item("NCT00000002", types=("COMBINATION_PRODUCT",)), item("NCT00000003", study="OBSERVATIONAL")],
             [item("NCT00000004", sponsor="Zeta Global Inc", cls="OTHER")]]
    out = gt.scan_full(gengine, cfg, confirm=True, fetch=Fabric(pages), sleep=lambda s: None)
    assert (out["state"], out["scanned"], out["in_scope"], out["seq_to"]) == ("staged", 4, 2, 500)
    assert out["combination_only"] == 1 and out["out_of_scope"]["not_interventional"] == 1
    res = gt.apply(gengine, cfg)
    assert (res["applied"], res["trials"], res["pending_apply"]) == (2, 2, 0)
    assert res["distinct_test_drugs"] == 1 and res["sponsors"] == 2  # 两个试验同一个药 SHRA1811
    preds = [p for p, _ in claims_of(gengine, "NCT00000004")]
    assert sorted(preds) == sorted(["trial.phase", "trial.status", "trial.first_posted", "trial.sponsor", "trial.sponsor_class",
                                    "trial.test_drugs", "trial.conditions", "trial.condition_ancestors"])
    claims = dict(claims_of(gengine, "NCT00000004"))
    assert claims["trial.sponsor_class"] == {"class": "OTHER"}
    assert claims["trial.test_drugs"]["drugs"][0]["object_id"] == "drug:dev_code:SHRA1811"
    assert claims["trial.condition_ancestors"] == [{"id": "D007938", "term": "Leukemic Disorders"}]
    with gengine.begin() as conn:  # 不写 studies/site_countries、不建对照药和组合产品试验的对象；国家说法只有 via=global 的、标未复核
        assert conn.execute(text("SELECT count(*) FROM atlas_claims WHERE predicate IN ('trial.studies','trial.site_countries')")).scalar() == 0
        oc = [r.value for r in conn.execute(text("SELECT value FROM atlas_claims WHERE predicate = 'org.country'"))]
        assert oc and all(v["via"] == "global" and v["review_status"] in ("模型判定未复核", "需复核") for v in oc)
        assert conn.execute(text("SELECT count(*) FROM atlas_objects WHERE name ILIKE '%comparator%'")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM atlas_objects WHERE object_id = 'trial:nct:NCT00000002'")).scalar() == 0
    again = gt.apply(gengine, cfg)
    assert again["applied"] == 0 and again["claims_added"] == 0
    assert gt.apply(gengine, cfg, redo=True)["claims_added"] == 0  # 重洗：同值不追加


def test_new_version_appends_only_what_changed_and_same_version_is_skipped(gengine, cfg):
    gt.scan_full(gengine, cfg, confirm=True, fetch=Fabric([[item("NCT00000001")]]), sleep=lambda s: None)
    gt.apply(gengine, cfg)
    r2 = gt.scan_full(gengine, cfg, confirm=True, fetch=Fabric([[item("NCT00000001")]]), sleep=lambda s: None)
    assert r2["stage_new"] == 0 and r2["stage_changed"] == 0
    changed = item("NCT00000001", seq=2, sponsor="Acme Bio Renamed Ltd", updated="2026-02-02")
    r3 = gt.scan_full(gengine, cfg, confirm=True, fetch=Fabric([[changed]]), sleep=lambda s: None)
    assert r3["stage_changed"] == 1
    res = gt.apply(gengine, cfg)
    preds = [p for p, _ in claims_of(gengine, "NCT00000001")]
    assert res["applied"] == 1 and preds.count("trial.sponsor") == 2 and preds.count("trial.phase") == 1


def test_gate_confirm_hold_file_and_hold_appearing_midway_then_resume(gengine, cfg, tmp_path):
    fab = Fabric([[item("NCT00000001")]])
    with pytest.raises(gt.Refused) as e:
        gt.scan_full(gengine, cfg, confirm=False, fetch=fab)
    assert e.value.code == 2 and fab.calls == []
    hold = Path(cfg["quiet_hold_file"])
    hold.write_text("")
    with pytest.raises(gt.Refused) as e:
        gt.scan_full(gengine, cfg, confirm=True, fetch=fab)
    assert e.value.code == 3 and fab.calls == []  # 标记在：不发任何请求
    hold.unlink()
    pages = [[item(f"NCT0000000{i}")] for i in range(1, 6)]
    fab = Fabric(pages, on_page=lambda i: hold.write_text("") if i == 1 else None)  # 读第 2 页时标记出现
    out = gt.scan_full(gengine, cfg, confirm=True, fetch=fab, sleep=lambda s: None)
    assert (out["state"], out["stop_reason"], out["pages"], out["in_scope"]) == ("stopped", "hold_file", 2, 2)
    with pytest.raises(gt.Refused):  # 标记还在：不能接着读
        gt.scan_full(gengine, cfg, confirm=True, resume=True, fetch=fab)
    hold.unlink()
    fab2 = Fabric(pages)
    out2 = gt.scan_full(gengine, cfg, confirm=True, resume=True, fetch=fab2, sleep=lambda s: None)
    assert out2["state"] == "staged" and out2["pages"] == 5 and out2["in_scope"] == 5  # 不重不漏
    assert fab2.calls[0][1]["cursor"] == "c2" and len(fab2.calls) == 3
    assert gt.summary(gengine, cfg)["trials"] == 5


def test_page_cap_stops_and_keeps_the_cursor(gengine, cfg):
    cfg["full"] = {"max_pages": 1, "max_items": 100, "max_seconds": 100}
    out = gt.scan_full(gengine, cfg, confirm=True, fetch=Fabric([[item("NCT00000001")], [item("NCT00000002")]]), sleep=lambda s: None)
    assert (out["state"], out["stop_reason"], out["pages"]) == ("stopped", "max_pages", 1)
    with gengine.begin() as conn:
        assert conn.execute(text("SELECT cursor FROM atlas_global_runs")).scalar() == "c1"


def test_census_flag_follows_latest_ok_pull_and_leaves_census_and_sponsor_tables_alone(gengine, cfg):
    seed_census(gengine)  # 普查盘 1 份 ok：NCT10000001–05
    gt.scan_full(gengine, cfg, confirm=True, sleep=lambda s: None, fetch=Fabric([
        [item("NCT10000001", sponsor="Alpha Pharma Co., Ltd."), item("NCT10000002", sponsor="Suzhou Raymon Pharmaceuticals")],
        [item("NCT20000001", sponsor="Zeta Global Inc")]]))
    with gengine.begin() as conn:
        before = [conn.execute(text(f"SELECT count(*) FROM {t}")).scalar() for t in ("atlas_census_members", "atlas_sponsors")]
    res = gt.apply(gengine, cfg)
    assert (res["trials"], res["in_census"], res["census_members"], res["census_missing"]) == (3, 2, 5, 3)  # 03–05 全球里没有
    with gengine.begin() as conn:
        after = [conn.execute(text(f"SELECT count(*) FROM {t}")).scalar() for t in ("atlas_census_members", "atlas_sponsors")]
    assert before == after


def test_recompute_after_global_sponsors_asks_no_model_and_keeps_sponsor_rows(gengine, cfg, tmp_path):
    """关键回归（裁定第 4 条）：全球申办方写进对象册以后重算申办方表，不问模型，申办方表行数不变。"""
    seed_census(gengine)
    census.sponsors("cn_drug_trials", engine=gengine, ask=Model(), out_dir=tmp_path)
    with gengine.begin() as conn:
        rows_before = conn.execute(text("SELECT count(*) FROM atlas_sponsors")).scalar()
    gt.scan_full(gengine, cfg, confirm=True, sleep=lambda s: None, fetch=Fabric([
        [item("NCT10000001", sponsor="Alpha Pharma Co., Ltd."), item("NCT20000001", sponsor="Zeta Global Inc"),
         item("NCT20000002", sponsor="Omega Therapeutics")]]))
    gt.apply(gengine, cfg)
    with gengine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_objects WHERE kind='org'")).scalar() >= 3  # 全球申办方对象确实进了
    ask = Model()
    out = census.sponsors("cn_drug_trials", engine=gengine, ask=ask, out_dir=tmp_path)
    assert not any(n in ask.calls for n in ("Zeta Global Inc", "Omega Therapeutics")) and ask.calls == ["Gamma Co"]  # 只重问上次失败的
    with gengine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_sponsors")).scalar() == rows_before == out["sponsors"]


def test_update_reads_changes_after_the_watermark_takes_latest_per_trial_and_resumes_without_gap(gengine, cfg):
    gt.scan_full(gengine, cfg, confirm=True, sleep=lambda s: None, fetch=Fabric([[item("NCT00000001", seq=10)]]))
    gt.apply(gengine, cfg)
    changes = [item("NCT00000001", seq=501, sponsor="Mid Name"), item("NCT00000001", seq=502, sponsor="Final Name", updated="2026-03-03"),
               item("NCT00000009", seq=503), item("NCT00000010", seq=504, study="OBSERVATIONAL"), item("NCT00000011", seq=505)]
    fab = Fabric(changes=[{**c} for c in changes])
    # 水位是全量记下的 500；第一次只允许读 1 页（2 条），停下
    cfg["incr"] = {"max_pages": 1, "max_items": 100, "max_seconds": 100}
    out = gt.update(gengine, cfg, confirm=True, fetch=fab, sleep=lambda s: None)
    assert (out["state"], out["stop_reason"], out["seq_to"]) == ("stopped", "max_pages", 502)
    cfg["incr"] = {"max_pages": 10, "max_items": 100, "max_seconds": 100}
    out2 = gt.update(gengine, cfg, confirm=True, fetch=fab, sleep=lambda s: None)
    assert out2["state"] == "staged" and out2["seq_from"] == 502 and out2["in_scope"] == 2  # 503、505；504 非干预性
    names = [v["name"] for p, v in claims_of(gengine, "NCT00000001") if p == "trial.sponsor"]
    assert names == ["Acme Bio Ltd", "Final Name"]  # 同一批里取序号大的，中间那个版本不写
    assert gt.summary(gengine, cfg)["trials"] == 3


def test_get_global_trial_shows_unreviewed_model_country_outside_census_and_sponsor_table_country_inside(gengine, cfg, tmp_path):
    seed_census(gengine)
    census.sponsors("cn_drug_trials", engine=gengine, ask=Model(), out_dir=tmp_path)
    gt.scan_full(gengine, cfg, confirm=True, sleep=lambda s: None, fetch=Fabric([
        [item("NCT10000001", sponsor="Alpha Pharma Co., Ltd."), item("NCT20000001", sponsor="Zeta Global Inc")]]))
    gt.apply(gengine, cfg)
    inside, outside = gt.get_global_trial("nct10000001", gengine), gt.get_global_trial("NCT20000001", gengine)
    assert inside["in_census"] and inside["sponsor_country"]["country"] == "CN" and inside["sponsor_country"]["status"] == "模型判定"
    assert not outside["in_census"] and outside["sponsor_country"]["status"] in ("模型判定未复核", "需复核")
    assert outside["sponsor_country"]["is_china"] is False  # 未复核的不算中国
    assert outside["sponsor_class"] == "INDUSTRY" and outside["condition_ancestors"] and gt.get_global_trial("NCT99999999", gengine) is None


def test_outside_sponsor_judged_china_is_flagged_needs_review_and_not_counted_china(gengine, cfg, monkeypatch):
    """R5/A4（11-30 裁定）：申办方表外的也问模型，标未复核；判成中国的标"需复核"，复核前不算中国；表内的不复制成说法。"""
    class M(Model):
        answers = {**Model.answers, "Zeta Global Inc": "US", "Hanzhou Newco": "CN"}

    monkeypatch.setattr(census, "ask_country", M())
    gt.scan_full(gengine, cfg, confirm=True, sleep=lambda s: None, fetch=Fabric([
        [item("NCT20000001", sponsor="Zeta Global Inc"), item("NCT20000002", sponsor="Hanzhou Newco")]]))
    gt.apply(gengine, cfg)
    z, h = gt.get_global_trial("NCT20000001", gengine), gt.get_global_trial("NCT20000002", gengine)
    assert z["sponsor_country"]["status"] == "模型判定未复核" and z["sponsor_country"]["country"] == "US"
    assert h["sponsor_country"]["status"] == "需复核" and h["sponsor_country"]["is_china"] is False
    with gengine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_sponsors")).scalar() == 0  # 申办方表不动


def test_no_country_writes_trials_without_asking_model_and_max_batches_stops_early(gengine, cfg, monkeypatch):
    """12-02（M68）：--no-country 只写试验对象和说法，不问模型、不写 org.country；--max-batches 写满 N 批就停，余下的下次接着写。"""
    class Boom(Model):
        def __call__(self, *a, **k):
            raise AssertionError("no-country 时不该问模型")

    monkeypatch.setattr(census, "ask_country", Boom())
    gt.scan_full(gengine, cfg, confirm=True, sleep=lambda s: None, fetch=Fabric([
        [item("NCT30000001", sponsor="Zeta Global Inc"), item("NCT30000002", sponsor="Hanzhou Newco")],
        [item("NCT30000003", sponsor="Other Newco")]]))
    cfg["apply_batch"] = 1
    first = gt.apply(gengine, cfg, countries=False, max_batches=2)
    assert (first["applied"], first["pending_apply"]) == (2, 1)
    rest = gt.apply(gengine, cfg, countries=False)
    assert (rest["applied"], rest["pending_apply"], rest["trials"]) == (1, 0, 3)
    assert "trial.sponsor" in [p for p, _ in claims_of(gengine, "NCT30000003")]
    with gengine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_claims WHERE predicate = 'org.country'")).scalar() == 0


# ── 12-02：对不上词表的病名原样留一条 ──────────────────────────────────────
def _cond_plan(conditions, mesh):
    it = item("NCT00000009")
    it["facts"]["conditions"], it["facts"]["condition_mesh"] = conditions, mesh
    plan = gt.global_plan(gt.extract_of(it))
    return next(c for c in plan["claims"] if c["predicate"] == "trial.conditions"), plan


def test_conditions_with_any_matched_term_get_no_raw_text_added():
    c, plan = _cond_plan(["AML", "Patients With Rare Weird Disease"], [{"id": "D015470", "term": "Leukemia"}])
    assert c["value"] == [{"object_id": "condition:mesh:D015470", "term": "Leukemia"}]
    assert [o["object_id"] for o in plan["objects"] if o["kind"] == "condition"] == ["condition:mesh:D015470"]


def test_conditions_all_unmatched_is_no_longer_an_empty_list():
    c, plan = _cond_plan(["  Long registry sentence about prostate cancer  ", "long registry sentence about PROSTATE cancer"], [])
    assert c["value"] == [{"term": "Long registry sentence about prostate cancer", "unmatched": True}]  # 去首尾空白，同句不重复
    assert not [o for o in plan["objects"] if o["kind"] == "condition"]
    assert _cond_plan([], [])[0]["value"] == []  # 登记上本来就没写：仍是空列表


def test_unmatched_conditions_are_written_once_and_redo_does_not_append_again(gengine, cfg):
    it = item("NCT00000001")
    it["facts"]["conditions"] = ["Leukemia", "Some free text disease"]
    gt.scan_full(gengine, cfg, confirm=True, fetch=Fabric([[it]]), sleep=lambda s: None)
    gt.apply(gengine, cfg, countries=False)
    n = lambda: len([1 for p, _ in claims_of(gengine, "NCT00000001") if p == "trial.conditions"])  # noqa: E731
    val = dict(claims_of(gengine, "NCT00000001"))["trial.conditions"]
    assert val == [{"object_id": "condition:mesh:D015470", "term": "Leukemia"}] and n() == 1
    it2 = item("NCT00000002")
    it2["facts"]["conditions"], it2["facts"]["condition_mesh"] = ["Some free text disease"], []
    gt.scan_full(gengine, cfg, confirm=True, fetch=Fabric([[it2]]), sleep=lambda s: None)
    gt.apply(gengine, cfg, countries=False)
    assert dict(claims_of(gengine, "NCT00000002"))["trial.conditions"] == [{"term": "Some free text disease", "unmatched": True}]
    assert gt.apply(gengine, cfg, redo=True, countries=False)["claims_added"] == 0 and n() == 1


def test_readers_tolerate_unmatched_conditions():
    from core_engine import object_page, programs
    v = [{"object_id": "condition:mesh:D015470", "term": "Leukemia"}, {"term": "free text", "unmatched": True}]
    assert programs._combos([{"object_id": "drug:dev_code:X1", "name": "X1"}],
                            [c for c in v if c.get("object_id")])[0]["mesh"] == "D015470"
    assert object_page.render("trial.conditions", v) == "Leukemia、free text（没对上词表）"
