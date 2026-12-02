"""M69 第二段（核心组）：是不是药名（R7）的提交、通过、跟着判、撤销；认药条判"这不是药名"通过后同样写（Q3）；自己提交的不能自己通过（Q7）；
只给老师判的 36 条的标记和状态（Q1）；撤销认药时自动连上来的一起回去；同药行带程序初判；同药和初判不一致要写说明。
借 test_drug_link 的 world（Gabapentin 1200mg/day 一个写法两个药对象），跑在一次性测试库，真库一行不碰。"""
import json

import pytest
from sqlalchemy import text
from test_drug_link import FOL, LONELY, REP, assign, latest, submit  # noqa: F401
from test_drug_link import world  # noqa: F401  (fixture)
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)
from test_submissions import obj, trial

from core_engine import drug_identity as di
from core_engine import judgments
from core_engine import submissions as S

T1, T2 = "u9teach", "u8teach"
NEW = "drug:name:gabapentin 1200 mg day new"


def name_check(eng, oid, verdict="unsure", by="name_gate"):
    with eng.begin() as c:
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.name_check', CAST(:v AS jsonb), 'registry')"),
                  {"s": oid, "v": json.dumps({"verdict": verdict, "by": by, "reason": "像剂量写法"})})


def nd_submit(eng, who="u111aaa", oid=REP, choice="not_drug", reason="dose_freq", note="只是剂量写法，不是药名"):
    S.claim(task="judgment", assignee=who, group_id="g1", want=1, engine=eng,
            candidates=[{"key": S.judgment_key("not_drug_name", oid, None), "object_id": oid, "other_id": None}])
    return S.submit(kind="not_drug_name", payload={"drug": oid, "note": note}, object_id=None, other_id=None, submitter=who, group_id="g1",
                    note=note, expect_claim_id=None, choice=choice, reason_code=reason, seconds=5, engine=eng)


def test_not_drug_name_needs_a_kind_and_a_pass_writes_name_check_for_the_spelling_and_revoke_restores(world):
    for d in (REP, FOL):
        name_check(world, d)
    with pytest.raises(S.ReviewError) as e:
        nd_submit(world, reason=None)
    assert e.value.code == "reason_required"
    with pytest.raises(S.ReviewError) as e:
        nd_submit(world, choice=None)
    assert e.value.code == "bad_choice"
    with world.connect() as c:
        before = judgments.drug_count(c)
    sid = nd_submit(world)["id"]
    out = S.approve(sid, decided_by=T1, engine=world)
    assert out["followed"] == 1
    for d in (REP, FOL):
        v = latest(world, d, "drug.name_check")
        assert v["method"] == "reviewed" and v["value"]["verdict"] == "not_drug_name" and v["value"]["by"] == "human"
        assert v["value"]["judgment_id"] == out["judgment_id"]
    with world.connect() as c:
        assert judgments.drug_count(c) == before - 2  # 不再算进药数
        j = c.execute(text("SELECT value FROM atlas_claims WHERE claim_id = :i"), {"i": out["judgment_id"]}).scalar()
    assert j["kind"] == "name_check" and j["submitted_by"] == "u111aaa" and j["by"] == T1
    with world.begin() as c:
        r = judgments.revoke(c, judgment_id=out["judgment_id"], note="判错了", by=T2)
    assert len(r["restored"]) == 2
    for d in (REP, FOL):
        v = latest(world, d, "drug.name_check")["value"]
        assert v["verdict"] == "unsure" and v["restored_by"] == r["judgment_id"]


def test_is_drug_leaves_the_unsure_list_and_enters_the_drug_link_list(world):
    with world.begin() as c:
        obj(c, NEW, "drug", "Zzqx Novel 7")
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.identity', CAST(:v AS jsonb), 'registry')"),
                  {"s": NEW, "v": json.dumps({"anchor": {"type": "new"}, "status": "new", "step": "new", "reason": "骨架里没有", "candidates": []})})
        trial(c, "NCT09", sponsor=None, drugs=[NEW], conds=["Asthma"], phase=["PHASE3"], quote="Zzqx Novel 7")
    name_check(world, NEW)
    assert NEW in {r["object"]["id"] for r in judgments.pending(kind="not_drug_name", engine=world)["rows"]}
    assert NEW not in {r["object"]["id"] for r in judgments.pending(kind="drug_link", engine=world)["rows"]}
    S.approve(nd_submit(world, oid=NEW, choice="is_drug", reason=None, note="是一个研发中的药")["id"], decided_by=T1, engine=world)
    assert latest(world, NEW, "drug.name_check")["value"]["verdict"] == "drug_name"
    assert NEW not in {r["object"]["id"] for r in judgments.pending(kind="not_drug_name", engine=world)["rows"]}
    row = next(r for r in judgments.pending(kind="drug_link", engine=world)["rows"] if r["object"]["id"] == NEW)
    assert row["reason"].startswith("人工判断是药名")


def test_drug_link_not_drug_choice_is_written_as_not_a_drug_name_and_leaves_the_link_list(world):
    sid = submit(world, choice="not_drug")["id"]
    out = S.approve(sid, decided_by=T1, engine=world)
    assert out["judgment_id"] and latest(world, REP, "drug.name_check")["value"]["verdict"] == "not_drug_name"
    assert latest(world, REP)["method"] == "registry"  # 认药那条没动
    assert REP not in {r["object"]["id"] for r in judgments.pending(kind="drug_link", engine=world)["rows"]}


def test_own_submission_cannot_be_approved_by_the_same_person(world):
    sid = submit(world, who=T1)["id"]
    with pytest.raises(S.ReviewError) as e:
        S.approve(sid, decided_by=T1, engine=world)
    assert e.value.code == "self_approve" and e.value.status == 409
    assert S.approve(sid, decided_by=T2, engine=world)["judgment_id"]


def test_teacher_batch_rows_are_marked_and_status_counts_correct(world, tmp_path, monkeypatch):
    f = tmp_path / "batch.json"
    f.write_text(json.dumps({"subclass": "dev_code/corroborated", "items": [
        {"object_id": REP, "name": "x", "why": "random", "expect_anchor": "skeleton:CHEMBL940"},
        {"object_id": LONELY, "name": "y", "why": "spot_check_unsure", "expect_anchor": "skeleton:CHEMBL940"}]}), encoding="utf-8")
    monkeypatch.setattr(judgments, "TEACHER_BATCH_FILE", f)
    rows = {r["object"]["id"]: r for r in judgments.pending(kind="drug_link", engine=world)["rows"]}
    assert rows[REP]["teacher_only"] is True and rows[REP]["teacher_batch"] == "dev_code/corroborated"
    st = S.teacher_batch_status(engine=world)
    assert st["total"] == 2 and st["open"] == 2 and not st["all_correct"]
    S.approve(submit(world, who=T1)["id"], decided_by=T2, engine=world)
    st = S.teacher_batch_status(engine=world)
    assert st["correct"] == 1 and st["open"] == 1 and not st["any_wrong"] and not st["all_correct"]


def test_revoking_a_link_also_reverts_objects_that_inherited_it_later(world):
    jid = S.approve(submit(world)["id"], decided_by=T1, engine=world)["judgment_id"]
    with world.begin() as c:
        obj(c, NEW, "drug", "GABAPENTIN 1200 MG / DAY")
    auto = {"anchor": {"type": "new"}, "status": "new", "step": "new", "reason": "程序：没对上", "matched_name": "", "candidates": [], "checks": {}}
    di.write_identity(world, {NEW: {"identity": auto, "method": "registry"}})
    assert latest(world, NEW)["value"]["step"] == "review_inherit"
    with world.begin() as c:
        r = judgments.revoke(c, judgment_id=jid, note="认错了", by=T2)
    assert r["effects"]["inherited_reverted"] == 1 and any(x.get("inherited") for x in r["restored"])
    got = latest(world, NEW)
    assert got["method"] == "registry" and got["value"]["step"] == "new" and got["value"]["restored_by"] == r["judgment_id"]


def test_same_drug_rows_carry_the_program_pick(world):
    with world.begin() as c:
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.possibly_same', CAST(:v AS jsonb), 'registry')"),
                  {"s": REP, "v": json.dumps({"object_id": LONELY, "status": "待人核", "evidence": "写法相近"})})
    rows = judgments.pending(kind="same_drug", engine=world)["rows"]
    assert rows and all(r["program_pick"] == "possibly_same" for r in rows)


def test_teacher_only_rows_come_first_and_a_revoked_approval_no_longer_counts(world, tmp_path, monkeypatch):
    f = tmp_path / "batch.json"
    f.write_text(json.dumps({"subclass": "dev_code/corroborated", "items": [{"object_id": REP, "name": "x", "why": "random", "expect_anchor": "skeleton:CHEMBL940"}]}),
                 encoding="utf-8")
    monkeypatch.setattr(judgments, "TEACHER_BATCH_FILE", f)
    with world.begin() as c:  # 再放一条比它档更靠前的普通认药行
        obj(c, NEW, "drug", "Zzqx 5mg/day other")
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.identity', CAST(:v AS jsonb), 'registry')"),
                  {"s": NEW, "v": json.dumps({"anchor": {"type": "human"}, "status": "human", "step": "gate", "reason": "转人工", "candidates": []})})
    links = [r for r in judgments.pending(kind="drug_link", engine=world)["rows"] if r["kind"] == "drug_link"]
    assert links[0]["object"]["id"] == REP and links[0]["teacher_only"]
    sid = submit(world, who=T1)["id"]
    jid = S.approve(sid, decided_by=T2, engine=world)["judgment_id"]
    assert S.teacher_batch_status(engine=world)["correct"] == 1
    with world.begin() as c:
        judgments.revoke(c, judgment_id=jid, note="验收撤销", by=T2)
    st = S.teacher_batch_status(engine=world)
    assert st["open"] == 1 and st["unsure"] == 0  # 通过后又撤销：回到没判，不算拿不准
    row = next(r for r in S.list_submissions(group_id=None, submitter=None, status=None, engine=world)["rows"] if r["id"] == sid)
    assert row["status"] == "approved" and row["judgment_revoked"] is True
