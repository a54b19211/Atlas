"""审核页改版（第一步）：同药并排面板、认药面板。跑在一次性测试库（同 test_submissions.py）。"""
import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)
from test_submissions import A, B, ORG, S, obj, trial, world  # noqa: F401  (fixtures)

from core_engine import drug_link_view as dlv
from core_engine import drug_panels as DP
from core_engine import evidence_panels as P

C = "drug:dev_code:C"
ORG2 = "org:registry_name:beta bio"


def rows(pn):
    return {r["key"]: r for r in next(s for s in pn["sections"] if s["key"] == "compare")["rows"]}


def sec(pn, key):
    return next(s for s in pn["sections"] if s["key"] == key)


def test_same_drug_side_by_side_marks_cells(world):
    with world.connect() as c:
        pn = DP.same_drug_panel(c, A, B)
    r = rows(pn)
    assert [x["label"] for x in r.values()] == ["名字", "名字类型", "申办方", "申请人（受理表、监管名单）", "受理号", "病", "期", "药类型", "靶点", "编号"]
    assert r["name"]["a"]["values"] == ["DrugA"] and r["name_type"]["a"]["values"] == ["研发代号"] and r["name"]["state"] == "only"
    assert r["sponsor"]["state"] == "same"           # 两边都在 Alpha Pharma 的试验里
    assert r["phase"]["state"] == "same"             # A: 3、2；B: 2、1 —— 有重合
    assert r["disease"]["state"] == "same"           # Asthma 两边都有
    assert r["drug_type"]["a"]["empty"] and r["drug_type"]["state"] == "missing" and r["target"]["state"] == "missing"
    assert sec(pn, "sponsor_warning")["warning"] is False
    assert sec(pn, "origin")["origins"][0]["text"] == "写法差一个字"
    assert sec(pn, "trials")["sides"][0]["trials_n"] == 2 and pn["other"]["name"] == "DrugB"


def test_same_drug_differing_sponsor_warns_and_missing_side_is_empty(world):
    with world.begin() as c:
        obj(c, C, "drug", "DrugC")
        obj(c, ORG2, "org", "Beta Bio")
        trial(c, "NCT09", sponsor=ORG2, drugs=[C], conds=["Gout"], phase=["PHASE3"], quote="DrugC")
        obj(c, "drug:dev_code:D", "drug", "DrugD")
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES ('trial:nct:NCT09', 'trial.sponsor', CAST(:v AS jsonb), 'registry')"),
                  {"v": '{"name": "Beta Bio", "object_id": "%s"}' % ORG2})
    with world.connect() as c:
        pn = DP.same_drug_panel(c, A, C)
        none = DP.same_drug_panel(c, A, "drug:dev_code:D")
    assert rows(pn)["sponsor"]["state"] == "differ" and rows(pn)["disease"]["state"] == "differ" and "申办方" in sec(pn, "compare")["differ"]
    assert sec(pn, "sponsor_warning")["warning"] is True and "格外小心" in sec(pn, "sponsor_warning")["text"]
    assert rows(none)["sponsor"]["b"]["empty"] is True and rows(none)["sponsor"]["state"] == "missing"
    assert sec(none, "sponsor_warning").get("empty") is True and sec(none, "trials")["sides"][1]["trials_n"] == 0


def test_panel_routes_by_kind(world, monkeypatch):
    assert P.panel("same_drug", A, B, engine=world)["kind"] == "same_drug"
    with pytest.raises(ValueError):
        P.panel("same_drug", A, None, engine=world)
    card = {"name": "X", "aliases": ["x1"], "matched_alias": "x1", "type": "Protein", "ids": {"node": "N1"}, "targets": ["T1"], "definition": ""}
    cand = {"cid": "c1", "anchor": "skeleton:N1", "name": "X", "source": "exact", "source_text": "整名相同", "why": "名字整个相同", "card": card}
    monkeypatch.setattr(dlv, "view", lambda conn, oid: {"object_id": oid, "name": "DrugA", "candidates": [cand], "ok": True,
                                                       "spelling_side": {"ref": oid, "name": "DrugA", "trials_n": 2, "trials": [], "origin": "来历"}})
    pn = P.panel("drug_link", A, engine=world)
    assert pn["ok"] is True and "origin" not in sec(pn, "spelling")
    assert sec(pn, "program_note")["text"] == "来历" and sec(pn, "program_note")["teacher_only"] is True and sec(pn, "program_note")["strength"] == "程序记录"
    assert sec(pn, "candidates")["candidates"] == [{k: cand[k] for k in ("cid", "anchor", "name", "source", "source_text", "why", "card")}]


def test_drug_link_without_candidates_is_empty(world, monkeypatch):
    monkeypatch.setattr(dlv, "view", lambda conn, oid: {"object_id": oid, "name": "DrugA", "candidates": [], "ok": False,
                                                       "spelling_side": {"ref": oid, "name": "DrugA", "trials_n": 0, "trials": [], "origin": None}})
    pn = P.panel("drug_link", A, engine=world)
    assert pn["ok"] is False and sec(pn, "spelling")["empty"] is True and sec(pn, "candidates")["empty"] is True


def test_same_drug_initial_is_possibly_same_and_differs_unless_same(world):
    got = P.initial("same_drug", A, B, answer="different", engine=world)
    assert got["has_initial"] and got["pick"] == "same" and got["differs"] is True
    assert P.initial("same_drug", A, B, answer="same", engine=world)["differs"] is False
    assert P.initial("same_drug", A, B, answer=None, engine=world)["differs"] is False
    assert P.initial("same_drug", A, "drug:dev_code:Z", engine=world) == {"has_initial": False}


def test_not_drug_name_panel_sections(world):
    with world.begin() as c:
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.name_check', CAST(:v AS jsonb), 'registry')"),
                  {"s": A, "v": '{"verdict": "unsure", "reason": "像剂量写法"}'})
    pn = P.panel("not_drug_name", A, engine=world)
    s = {x["key"]: x for x in pn["sections"]}
    assert pn["kind"] == "not_drug_name" and pn["question"] == "这个写法是不是一个药名？" and s["spelling"]["trials_n"] == 2
    assert s["r7"]["reason"] == "像剂量写法" and s["r7"]["teacher_only"] is True and s["trials"]["trials"][0]["quote"]
    empty = {x["key"]: x for x in P.panel("not_drug_name", B, engine=world)["sections"]}
    assert empty["r7"]["empty"] is True and empty["origin"].get("text") or empty["origin"].get("empty")


def test_origin_text_drops_internal_record_names():
    from core_engine.drug_panels import clean_origin

    assert clean_origin("可能是受理表多打了一个 1，待人核（M20 12-01 记录）") == "可能是受理表多打了一个 1，待人核"
    assert clean_origin("没有记录名的原话") == "没有记录名的原话" and clean_origin(None) is None


def test_program_note_rewrites_program_words():
    from core_engine.drug_panels import program_note as pn_

    assert pn_("hard_id 这一层最近一次抽检没过（抽 200 错 14），自动连撤成候选") == "研发代号、公开库编号这一类自动认药抽检没过门（抽 200 错 14），所以请人判"
    assert pn_("名字不像一个具体的药名（复方或多个药写在一起），不自动连，出候选", "Semaglutide, 1.34 mg/mL") == "写法带了剂量，程序没认出来，请人判"
    assert "多个药写在一起" in pn_("名字不像一个具体的药名（复方或多个药写在一起），不自动连，出候选", "Cisplatin/Carboplatin")
    assert pn_("同一个库（skeleton）里对上不止一个药，转人工", "Pemetrexed 500 mg/m^2") == "写法带了剂量，程序没认出来，请人判"
    assert pn_("某句新话 hard_id") == "某句新话 编号类" and pn_(None) is None


def test_same_drug_cells_are_chinese_and_ids_are_public_only(world):
    with world.connect() as c:
        r = rows(DP.same_drug_panel(c, A, B))
    assert sorted(r["phase"]["a"]["values"]) == ["三期", "二期"] and r["ids"]["a"]["values"] == ["没有公开库编号"]
    assert DP._ids_zh("x", "dev_code", {"node": "CHEMBL1", "ncit": "C1"}) == ["NCIt 编号 C1", "ChEMBL 编号 CHEMBL1"]


def test_ambiguous_match_without_dose_never_says_dose():
    from core_engine.drug_panels import program_note as pn_

    got = pn_("同一个库（skeleton）里对上不止一个药，转人工", "Pembrolizumab")
    assert got == "同一个名字对上了不止一个药，程序没法自己选，请人判" and "剂量" not in got
    assert "剂量" in pn_("同一个库（skeleton）里对上不止一个药，转人工", "Pembrolizumab 200 mg")
