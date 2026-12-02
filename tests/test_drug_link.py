"""M69 认药人核（V069）：学生对一个写法选候选、老师通过才写人确认的认药，同写法的现有记录跟着连，撤销一起回去；
候选现算、依据不全不发。跑在一次性测试库 atlas_test_<随机>（同 test_objects_reset.py），真库一行不碰。"""
import json
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)
from test_submissions import obj, trial

from core_engine import drug_link_view as dlv
from core_engine import judgments
from core_engine import submissions as S

VERS = Path(__file__).resolve().parents[1] / "migration" / "versions"
REP, FOL, LONELY = "drug:dev_code:g1", "drug:dev_code:g2", "drug:dev_code:g3"  # 同写法两个（大小写不同）、一个没有出处的
ORG = "org:registry_name:alpha pharma"


def identity(c, oid, reason="转人工：带剂量的写法", **extra):
    c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.identity', CAST(:v AS jsonb), 'registry')"),
              {"s": oid, "v": json.dumps({"anchor": {"type": "human"}, "status": "human", "step": "gate", "reason": reason, "matched_name": "", "candidates": [],
                                          "checks": {}, **extra})})


@pytest.fixture
def world(engine):  # noqa: F811
    with engine.begin() as c:
        for f in ("V029__skeleton.sql", "V031__drug_identity.sql", "V066__review_submissions_labels.sql", "V067__review_evidence_reasons.sql",
                  "V068__review_assignments.sql", "V069__m69_drug_link_kinds.sql", "V070__judgment_kinds_choices.sql", "V071__review_page_redesign.sql"):
            c.exec_driver_sql((VERS / f).read_text(encoding="utf-8"))
        c.execute(text("INSERT INTO atlas_skeleton_versions (version_id, name, version, dataset_doi, license, status) VALUES (1, 'OptimusKG', '3.2', 'x', 'x', 'active')"))
        nodes = [("CHEMBL940", "drug", "chembl", "CHEMBL940", "GABAPENTIN"), ("GENE1", "gene", "ncbi", "1", "CACNA2D1"), ("DIS1", "disease", "mondo", "1", "neuropathic pain")]
        for nid, k, sch, val, nm in nodes:
            c.execute(text("INSERT INTO atlas_skel_nodes (version_id, node_id, kind, id_scheme, id_value, name, symbol, xrefs) VALUES (1, :n, :k, :s, :v, :nm, :sy, CAST(:x AS jsonb))"),
                      {"n": nid, "k": k, "s": sch, "v": val, "nm": nm, "sy": nm if k == "gene" else None, "x": json.dumps({"source_ids": ["DB00996"]} if k == "drug" else {})})
        c.execute(text("INSERT INTO atlas_skel_aliases (version_id, node_id, alias_norm, alias, alias_kind) VALUES (1, 'CHEMBL940', 'gabapentin', 'gabapentin', 'name')"))
        c.execute(text("UPDATE atlas_skel_nodes SET node_type = 'Small molecule' WHERE node_id = 'CHEMBL940'"))
        for no, kind, dst in ((1, "drug_gene", "GENE1"), (2, "drug_disease", "DIS1")):
            c.execute(text("INSERT INTO atlas_skel_edges (version_id, edge_no, edge_kind, src_id, dst_id) VALUES (1, :n, :k, 'CHEMBL940', :d)"), {"n": no, "k": kind, "d": dst})
        obj(c, ORG, "org", "Alpha Pharma")
        obj(c, REP, "drug", "Gabapentin 1200mg/day")
        obj(c, FOL, "drug", "gabapentin 1200MG/DAY")
        obj(c, LONELY, "drug", "Zzqx 5mg/day")
        for d in (REP, FOL, LONELY):
            identity(c, d, reason="转人工：带剂量的写法" if d != LONELY else "")
        trial(c, "NCT01", sponsor=ORG, drugs=[REP, FOL], conds=["Neuropathic pain"], phase=["PHASE3"], quote="Gabapentin 1200mg/day")
    return engine


def assign(eng, who, oid):
    return S.claim(task="judgment", assignee=who, group_id="g1", want=1, engine=eng,
                   candidates=[{"key": S.judgment_key("drug_link", oid, None), "object_id": oid, "other_id": None}])


def submit(eng, who="u111aaa", oid=REP, anchor="skeleton:CHEMBL940", reason="salt_form", choice=None, **kw):
    assign(eng, who, oid)
    payload = {"drug": oid, "note": "去掉剂量就是这个药"}
    if anchor and choice is None:
        payload["anchor"] = anchor
    return S.submit(kind="drug_link", payload=payload, object_id=None, other_id=None, submitter=who, group_id="g1", note="去掉剂量就是这个药",
                    expect_claim_id=None, choice=choice, reason_code=reason if choice is None else None, seconds=7, engine=eng, **kw)


def latest(eng, oid, pred="drug.identity"):
    with eng.connect() as c:
        return c.execute(text("SELECT claim_id, value, method FROM atlas_claims WHERE subject_id=:s AND predicate=:p ORDER BY claim_id DESC LIMIT 1"), {"s": oid, "p": pred}).mappings().one()


def test_candidates_come_with_source_and_card(world):
    with world.connect() as c:
        v = dlv.view(c, REP, force=True)
    assert v["ok"] and len(v["candidates"]) == 1
    cand = v["candidates"][0]
    assert cand["anchor"] == "skeleton:CHEMBL940" and cand["source"] == "dose_stripped" and cand["source_text"] == "去掉剂量后相同"
    card = cand["card"]
    assert card["targets"] == ["CACNA2D1"] and card["ids"]["node"] == "CHEMBL940"
    assert "diseases" not in card  # 底图的药—病线不等于这个药治什么病，不给人看
    assert card["type"] == "Small molecule" and card["matched_alias"] == "gabapentin" and card["aliases"][0] == "gabapentin"  # 对上的那个别名放最前
    assert "originator" not in card  # 没有这项数据就没有这一行
    assert "去掉剂量后" in cand["why"] and "gabapentin" in cand["why"]
    assert v["spelling_side"]["trials_n"] == 1


def test_no_evidence_not_handed_out_and_not_accepted(world):
    assert assign(world, "u111aaa", LONELY)["new"] == 0  # 没有出处也没有候选：不发
    assert assign(world, "u111aaa", REP)["new"] == 1
    with pytest.raises(S.ReviewError) as e:
        S.submit(kind="drug_link", payload={"drug": LONELY, "note": "x"}, object_id=None, other_id=None, submitter="u111aaa", group_id="g1", note="x",
                 expect_claim_id=None, choice="unsure", engine=world)
    assert e.value.code in ("no_evidence", "not_assigned")


def test_submit_checks_candidate_and_reason(world):
    with pytest.raises(S.ReviewError) as e:
        submit(world, anchor="skeleton:NOPE")
    assert e.value.code == "bad_candidate"
    with pytest.raises(S.ReviewError) as e:
        submit(world, reason=None)
    assert e.value.code == "reason_required"
    with pytest.raises(S.ReviewError) as e:
        submit(world, reason="case_space_hyphen")  # 去掉大小写空格连字符后并不相同：置灰、也不放行
    assert e.value.code == "reason_mismatch"
    with pytest.raises(S.ReviewError) as e:
        submit(world, choice="same")
    assert e.value.code == "bad_choice"


def test_approve_writes_human_link_follows_same_spelling_and_revoke_restores(world):
    before_rep, before_fol = latest(world, REP), latest(world, FOL)
    sid = submit(world)["id"]
    sub = S.list_submissions(group_id=None, submitter=None, status=None, engine=world)["rows"][0]
    assert sub["payload"]["cand"]["name"] == "GABAPENTIN" and sub["expect_claim_id"] == before_rep["claim_id"]
    out = S.approve(sid, decided_by="u9teach", engine=world)
    assert out["status"] == "approved" and out["judgment_id"] and out["followed"] == 1
    rep, fol = latest(world, REP), latest(world, FOL)
    assert rep["method"] == "reviewed" and rep["value"]["status"] == "matched" and rep["value"]["step"] == "review"
    assert rep["value"]["anchor"]["node_ids"] == ["CHEMBL940"] and rep["value"]["judgment_id"] == out["judgment_id"]
    assert fol["value"]["step"] == "review_follow" and fol["value"]["follows"] == REP and fol["value"]["anchor"] == rep["value"]["anchor"]  # 同写法的现有记录跟着连
    j = latest(world, REP, "human.judgment")["value"]
    assert (j["submitted_by"], j["by"], j["submission_id"]) == ("u111aaa", "u9teach", sid) and j["submitted_at"] and j["at"]  # 两个人、两个时间
    assert latest(world, LONELY)["value"]["status"] == "human"  # 别的写法不动
    rv = judgments.do_revoke(engine=world, judgment_id=out["judgment_id"], note="连错了", by="u9teach")
    assert rv["revokes"] == out["judgment_id"]
    for oid, before in ((REP, before_rep), (FOL, before_fol)):
        now = latest(world, oid)
        assert now["value"]["status"] == "human" and now["value"]["reason"] == before["value"]["reason"] and now["value"]["restored_by"] == rv["judgment_id"]


def test_reject_and_opinion_choices_write_nothing(world):
    n = lambda: world.connect().execute(text("SELECT count(*) FROM atlas_claims")).scalar_one()  # noqa: E731
    sid = submit(world)["id"]
    base = n()
    S.reject(sid, decided_by="u9teach", reason="候选不对", engine=world)
    assert n() == base and latest(world, REP)["value"]["status"] == "human"
    for who, oid, ch in (("u222bbb", REP, "none_of_these"), ("u444ddd", FOL, "unsure")):  # 一条最多分给两个人
        sid = submit(world, who=who, oid=oid, choice=ch)["id"]
        out = S.approve(sid, decided_by="u9teach", engine=world)
        assert out["status"] == "approved" and out["judgment_id"] is None
    assert n() == base
    # M69 第二段 Q3：选“这不是药名”的，老师通过后写成不是药名（drug.name_check），认药那条不动
    out = S.approve(submit(world, who="u333ccc", oid=FOL, choice="not_drug")["id"], decided_by="u9teach", engine=world)
    assert out["judgment_id"] and latest(world, FOL, "drug.name_check")["value"]["verdict"] == "not_drug_name"
    assert latest(world, FOL)["value"]["status"] == "human"


def test_representative_is_the_smallest_object_id():
    rows = [{"subject_id": s, "name": n, "status": "human", "reason": "", "merge_cand": False, "step": "gate", "gate_reason": "", "subclass": None}
            for s, n in (("drug:dev_code:z", "ABC 5mg/day"), ("drug:dev_code:a", "abc 5MG/DAY"))]
    g = judgments.link_groups(rows, {}, {"drug:dev_code:z": 1, "drug:dev_code:a": 3})
    assert len(g) == 1 and g[0]["object_id"] == "drug:dev_code:a" and g[0]["tier"] == 1


def test_router_model_accepts_drug_link_payload_and_refuses_extra_keys():
    from pydantic import ValidationError

    from api.routers.judgment_review import MODELS, SubmitIn

    ok = MODELS["drug_link"].model_validate({"drug": REP, "anchor": "skeleton:CHEMBL940", "note": "x", "verdict": None, "expect_claim_id": 5}).model_dump()
    assert ok["drug"] == REP and ok["anchor"] == "skeleton:CHEMBL940"
    with pytest.raises(ValidationError):
        MODELS["drug_link"].model_validate({"drug": REP, "note": "x", "payload": 1})
    SubmitIn(kind="drug_link", payload={}, submitter="u111aaa", group_id="g1", note="x", choice="none_of_these")
    SubmitIn(kind="not_drug_name", payload={}, submitter="u111aaa", group_id="g1", note="x", choice="is_drug")  # M69 第二段 R7
    with pytest.raises(ValidationError):
        SubmitIn(kind="no_such_kind", payload={}, submitter="u111aaa", group_id="g1", note="x")


def test_card_matched_alias_definition_and_neutral_source(world):
    """写法里整词出现的别名标亮（别名多时也不被截掉）；定义按 UMLS → NCI → 底图摘要；来源文字不提“原来连过”。"""
    pid = "ZZP1"
    with world.begin() as c:
        c.execute(text("INSERT INTO atlas_skel_nodes (version_id, node_id, kind, id_scheme, id_value, name, xrefs, props, node_type) VALUES (1, :n, 'drug', 'chembl', :n, 'ZORKUMAB', CAST(:x AS jsonb), CAST(:p AS jsonb), 'Antibody')"),
                  {"n": pid, "x": json.dumps({"source_ids": ["X1"]}), "p": json.dumps({"mrdef": "UMLS definition text", "description": "skeleton summary"})})
        for a in ["aaa one", "aab two", "aac three", "aad four", "aae five", "aaf six", "zprolia"]:  # 字母序第 7 个才是对上的，旧写法会被截掉
            c.execute(text("INSERT INTO atlas_skel_aliases (version_id, node_id, alias_norm, alias, alias_kind) VALUES (1, :n, :a, :a, 'name')"), {"n": pid, "a": a})
        c.execute(text("INSERT INTO atlas_skel_nodes (version_id, node_id, kind, id_scheme, id_value, name, xrefs, props) VALUES (1, 'ZZP2', 'drug', 'chembl', 'ZZP2', 'Plainmab', CAST(:x AS jsonb), CAST(:p AS jsonb))"),
                  {"x": json.dumps({"source_ids": ["X2"]}), "p": json.dumps({"description": "skeleton summary only"})})
        c.execute(text("INSERT INTO atlas_skel_nodes (version_id, node_id, kind, id_scheme, id_value, name, xrefs, props) VALUES (1, 'ZZP3', 'drug', 'chembl', 'ZZP3', 'Emptymab', CAST(:x AS jsonb), '{}')"),
                  {"x": json.dumps({"source_ids": ["X3"]})})
    ver = {"skel": 1, "ncit": None, "chembl": None}
    with world.connect() as c:
        cd = dlv.card(c, f"skeleton:{pid}", ver, None, "Zorkumab 60 mg/ml [ZProlia]")
        assert cd["matched_alias"] == "zprolia" and cd["aliases"][0] == "zprolia" and len(cd["aliases"]) == 6
        assert (cd["definition"], cd["definition_source"]) == ("UMLS definition text", "UMLS")
        c2 = dlv.card(c, "skeleton:ZZP2", ver, None, "Plainmab 5 mg")
        assert (c2["definition"], c2["definition_source"]) == ("skeleton summary only", "底图摘要") and c2["matched_alias"] is None
        assert dlv.card(c, "skeleton:ZZP3", ver, None, "x")["definition"] == ""
    # 来源文字：earlier 按实际依据显示，哪里都不提“撤回”“连过”
    with world.begin() as c:
        obj(c, "drug:dev_code:g9", "drug", "Qqq 60 mg/ml [ZProlia]")
        identity(c, "drug:dev_code:g9", revoked_from={"via": "alias", "anchor": {"type": "skeleton", "node_ids": [pid]}})
    with world.connect() as c:
        cands = dlv.candidates(c, "drug:dev_code:g9")
    assert cands and cands[0]["source"] == "earlier" and cands[0]["source_text"] == "别名里有这个写法"
    assert not any(w in cands[0]["source_text"] + cands[0]["why"] for w in ("撤回", "连到过", "对上过", "原来"))
    assert all(not any(w in t for w in ("撤回", "连到过", "对上过", "原来")) for t in dlv.SOURCE_TEXT.values())
