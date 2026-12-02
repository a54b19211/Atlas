"""公网审核（V066）：提交判断先待老师过、通过才写说法并记两个人；标注两人各一遍、分歧老师定。
跑在一次性测试库 atlas_test_<随机>（同 test_objects_reset.py），真库一行不碰。"""
import csv
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from api.main import app
from config.settings import APP
from core_engine import submissions as S

V066 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V066__review_submissions_labels.sql"
V067 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V067__review_evidence_reasons.sql"
V071 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V071__review_page_redesign.sql"
V068 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V068__review_assignments.sql"
A, B = "drug:dev_code:A", "drug:dev_code:B"
ORG = "org:registry_name:alpha pharma"


def obj(conn, oid, kind, name=""):
    conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES (:o, :k, :sc, :v, :n)"),
                 {"o": oid, "k": kind, "sc": oid.split(":", 2)[1], "v": oid.split(":", 2)[2], "n": name})


def n_claims(eng, pred=None):
    with eng.connect() as c:
        return c.execute(text("SELECT count(*) FROM atlas_claims WHERE (CAST(:p AS text) IS NULL OR predicate = :p)"), {"p": pred}).scalar_one()


@pytest.fixture
def world(engine):  # noqa: F811
    with engine.begin() as c:
        c.exec_driver_sql(V066.read_text(encoding="utf-8"))
        c.exec_driver_sql(V067.read_text(encoding="utf-8"))
        c.exec_driver_sql(V068.read_text(encoding="utf-8"))
        c.exec_driver_sql(V071.read_text(encoding="utf-8"))
        # V070（M69 第二段）才放宽 choice 约束；这里先在测试库里放宽，才能测“依据不够”
        c.exec_driver_sql("ALTER TABLE judgment_submissions DROP CONSTRAINT IF EXISTS judgment_submissions_choice_check; ALTER TABLE judgment_submissions ADD CONSTRAINT judgment_submissions_choice_check CHECK (choice IN ('unsure','not_drug','none_of_these','insufficient'))")
        obj(c, ORG, "org", "Alpha Pharma")
        c.execute(text("INSERT INTO atlas_sponsors (name_norm, name, country, country_method, needs_review) VALUES ('alpha pharma', 'Alpha Pharma', 'CN', 'model', TRUE)"))
        for d in "AB":
            obj(c, f"drug:dev_code:{d}", "drug", f"Drug{d}")
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.possibly_same', CAST(:v AS jsonb), 'registry')"),
                  {"s": A, "v": json.dumps({"object_id": B, "status": "待人核", "evidence": "写法差一个字"})})
        trial(c, "NCT01", sponsor=ORG, drugs=[A], conds=["Asthma"], phase=["PHASE3"], quote="DrugA tablet")
        trial(c, "NCT02", sponsor=ORG, drugs=[A, B], conds=["Cough", "Cold"], phase=["PHASE2"], quote="DrugA / DrugB")
        trial(c, "NCT03", sponsor=ORG, drugs=[B], conds=["Asthma"], phase=["PHASE1"], quote="DrugB")
        trial(c, "NCT05", sponsor=None, drugs=[], conds=[], phase=[], quote="x", sponsor_quote="Astellas pharma Inc.")
        trial(c, "NCT04", sponsor=None, drugs=[], conds=[], phase=[], quote="参苓健脾胃颗粒", sponsor_quote="Astellas Pharma Inc")
    return engine


def trial(c, nct, *, sponsor, drugs, conds, phase, quote, sponsor_quote=""):
    sid = f"trial:nct:{nct}"
    obj(c, sid, "trial", nct)
    add = lambda pred, val, q="": c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, quote) VALUES (:s, :p, CAST(:v AS jsonb), 'registry', :q)"),  # noqa: E731
                                           {"s": sid, "p": pred, "v": json.dumps(val), "q": q})
    add("trial.test_drugs", {"drugs": [{"name": d.split(":")[-1], "object_id": d} for d in drugs]}, quote)
    add("trial.sponsor", {"name": "Alpha Pharma" if sponsor else "x", "object_id": sponsor or "org:registry_name:x"}, sponsor_quote or "Alpha Pharma")
    add("trial.conditions", [{"term": t, "object_id": "condition:mesh:" + t} for t in conds])
    add("trial.phase", phase)


def assign(eng, who, kind="same_drug", a=A, b=B):
    S.claim(task="judgment", assignee=who, group_id="g1", want=1, candidates=[{"key": S.judgment_key(kind, a, b), "object_id": a, "other_id": b}], engine=eng)


def sub_drug(eng, who="u111aaa", a=A, b=B, **kw):
    assign(eng, who, "same_drug", a, b)
    return S.submit(kind="same_drug", payload={"drug_a": a, "drug_b": b, "verdict": "same", "note": "同一个"}, object_id=None, other_id=None,
                    submitter=who, group_id="g1", note="同一个", expect_claim_id=kw.get("expect"), engine=eng,
                    reason_code=kw.get("reason", "same_id"), seconds=kw.get("seconds"), choice=kw.get("choice"))


def test_submit_writes_no_claims_and_blocks_a_second_pending_on_same_pair(world):
    before = n_claims(world)
    out = sub_drug(world)
    assert out["status"] == "pending_teacher" and n_claims(world) == before
    with pytest.raises(S.ReviewError) as e:  # 同一个人同一条只许一条待过
        sub_drug(world)
    assert e.value.status == 409 and e.value.code == "pending_exists"
    with pytest.raises(S.ReviewError) as e:  # 成对不分先后
        sub_drug(world, a=B, b=A)
    assert e.value.status == 409
    sub_drug(world, who="u222bbb", a=B, b=A)  # 分给了第二个人，他也能交；老师各看各的
    assert S.list_submissions(group_id="g1", submitter=None, status="pending_teacher", engine=world)["count"] == 2
    with pytest.raises(S.ReviewError) as e:  # 第三个人分不到：同一条最多两个人
        sub_drug(world, who="u333ccc")
    assert e.value.code == "not_assigned" and S.assigned(task="judgment", assignee="u333ccc", engine=world)["keys"] == []


def test_approve_writes_judgment_with_both_people_and_applies_in_one_go(world):
    sid = sub_drug(world)["id"]
    out = S.approve(sid, decided_by="u9teach", engine=world)
    assert out["status"] == "approved" and out["judgment_id"]
    with world.connect() as c:
        v = c.execute(text("SELECT value FROM atlas_claims WHERE claim_id=:i"), {"i": out["judgment_id"]}).scalar_one()
        ident = c.execute(text("SELECT count(*) FROM atlas_claims WHERE predicate='drug.identity' AND method='reviewed'")).scalar_one()
    assert v["by"] == "u9teach" and v["submitted_by"] == "u111aaa" and v["submission_id"] == sid and v["kind"] == "same_drug"
    assert ident == 1
    row = S.list_submissions(group_id=None, submitter="u111aaa", status=None, engine=world)["rows"][0]
    assert row["status"] == "approved" and row["decided_by"] == "u9teach" and row["judgment_id"] == out["judgment_id"] and row["decided_at"]
    with pytest.raises(S.ReviewError) as e:  # 重复通过
        S.approve(sid, decided_by="u9teach", engine=world)
    assert e.value.status == 409
    # 通过后同一对可以再提交（旧的不再是待过）
    assert sub_drug(world, who="u222bbb")["id"] != sid


def test_direct_judgment_has_no_submission_fields_and_extra_does_not_leak(world):
    from core_engine import judgments as J
    S.approve(sub_drug(world)["id"], decided_by="u9teach", engine=world)
    out = J.apply("country", engine=world, org_id=ORG, country="CN", note="直接判", by="u9teach")
    with world.connect() as c:
        v = c.execute(text("SELECT value FROM atlas_claims WHERE claim_id=:i"), {"i": out["judgment_id"]}).scalar_one()
    assert "submitted_by" not in v and "submission_id" not in v


def test_approve_with_stale_expect_claim_id_is_409_and_stays_pending(world):
    sid = sub_drug(world, expect=99999)["id"]
    before = n_claims(world)
    with pytest.raises(S.ReviewError) as e:
        S.approve(sid, decided_by="u9teach", engine=world)
    assert e.value.status == 409 and e.value.code == "changed"
    assert n_claims(world) == before
    assert S.list_submissions(group_id=None, submitter=None, status="pending_teacher", engine=world)["count"] == 1


def test_country_submission_and_reject_writes_nothing(world):
    assign(world, "u111aaa", "country", ORG, None)
    sid = S.submit(kind="country", payload={"org_id": ORG, "country": "CN", "note": "n"}, object_id=ORG, other_id=None, submitter="u111aaa",
                   group_id="g1", note="n", expect_claim_id=None, reason_code="registered_cn", engine=world)["id"]
    before = n_claims(world)
    assert S.reject(sid, decided_by="u9teach", reason="证据不足", engine=world)["status"] == "rejected"
    assert n_claims(world) == before
    row = S.list_submissions(group_id="g1", submitter=None, status="rejected", engine=world)["rows"][0]
    assert row["reject_reason"] == "证据不足" and row["decided_by"] == "u9teach"
    with pytest.raises(S.ReviewError):
        S.approve(sid, decided_by="u9teach", engine=world)
    with world.begin() as c:
        c.execute(text("DELETE FROM judgment_submissions WHERE id = :i"), {"i": sid})
    S.approve(S.submit(kind="country", payload={"org_id": ORG, "country": "CN", "note": "n"}, object_id=None, other_id=None, submitter="u111aaa",
                       group_id="g1", note="n", expect_claim_id=None, reason_code="registered_cn", engine=world)["id"], decided_by="u9teach", engine=world)
    assert n_claims(world, "org.country") == 1


def known_csv(tmp_path):
    p = tmp_path / "known.csv"
    snap = lambda k, ks, t: json.dumps({"keeper": {"entity_name": k, "entity_type": t}, "absorbed": [{"entity_name": x} for x in ks]})  # noqa: E731
    with p.open("w", encoding="utf-8", newline="") as f:
        f.write("标题行\n")
        w = csv.writer(f)
        w.writerow(["id", "before_snapshot", "is_rolled_back"])
        w.writerow([1, snap("Treating to New Targets Study (TNT)", ["TNT", "tnt", "Treating to New Targets Study (TNT)"], "ClinicalTrial"), "f"])
        w.writerow([2, snap("参苓健脾胃颗粒", ["参苓健脾胃颗粒"], "Drug"), "f"])
        w.writerow([3, snap("Astellas Pharma Inc", ["Astellas pharma Inc."], "Company"), "f"])
        w.writerow([4, snap("X Co", ["Y Co"], "Company"), "t"])
    return p


def test_known_pairs_only_two_different_writings(tmp_path):
    pairs, st = S.known_pairs(known_csv(tmp_path))
    names = {frozenset((p["a"]["name"], p["b"]["name"])) for p in pairs}
    assert len(pairs) == 2 and frozenset(("Treating to New Targets Study (TNT)", "TNT")) in names  # tnt 小写、同名、撤销的都不算
    assert all(p["known_answer"] == "same" for p in pairs) and st["rows"] == 4


def test_real_known_csv_gives_pairs():
    if not S.KNOWN_CSV.exists():
        pytest.skip("没有旧库标准答案文件")
    pairs, st = S.known_pairs()
    assert st["rows"] == 46 and 20 <= len(pairs) <= 46


def test_refresh_is_idempotent_and_labeling_flow(world, tmp_path):
    csvp = known_csv(tmp_path)
    r1 = S.refresh_items(engine=world, known_csv=csvp)
    r2 = S.refresh_items(engine=world, known_csv=csvp)
    # 试验名（ClinicalTrial）在登记里取不到依据，不出题：只剩 1 道待核 + 1 道公司的已知答案
    assert r1["added"] == 2 and r1["known_pairs"] == 2 and r1["pending_items"] == 1 and r1["no_evidence"] == 1 and r2["added"] == 0 and r2["total"] == 2
    # u1 拿到题：不带已知答案
    first = S.next_item(labeler="u1aaaa", group_id="g1", engine=world)
    assert set(first) == {"item_id", "a", "b", "assigned", "done", "evidence"} and first["assigned"] == 1 and first["done"] == 0
    assert S.next_item(labeler="u1aaaa", group_id="g1", engine=world)["item_id"] == first["item_id"]  # 没答之前还是这一道
    assert all(side["trials_n"] >= 0 and len(side["trials"]) <= 3 for side in first["evidence"])
    assert "known_answer" not in json.dumps(first)
    S.answer(first["item_id"], labeler="u1aaaa", group_id="g1", answer="same", note="", engine=world)
    with pytest.raises(S.ReviewError) as e:  # 同一人同一题只能一次
        S.answer(first["item_id"], labeler="u1aaaa", group_id="g1", answer="different", note="", engine=world)
    assert e.value.status == 409
    assert S.next_item(labeler="u1aaaa", group_id="g1", engine=world)["item_id"] != first["item_id"]
    # u2 先补只差一人的那道
    assert S.next_item(labeler="u2bbbb", group_id="g1", engine=world)["item_id"] == first["item_id"]
    S.answer(first["item_id"], labeler="u2bbbb", group_id="g1", answer="different", note="像不同的", engine=world)
    with pytest.raises(S.ReviewError) as e:  # 分满两人，第三个人没分到
        S.answer(first["item_id"], labeler="u3cccc", group_id="g2", answer="same", note="", engine=world)
    assert e.value.code == "not_assigned"
    assert S.next_item(labeler="u3cccc", group_id="g2", engine=world)["item_id"] != first["item_id"]
    d = S.disputes(group_id="g1", engine=world)
    assert d["count"] == 1 and d["rows"][0]["agree"] is False and S.disputes(group_id="g2", engine=world)["count"] == 0
    with pytest.raises(S.ReviewError) as e:  # 没有分歧的不用定
        other = S.next_item(labeler="u1aaaa", group_id="g1", engine=world)["item_id"]
        S.decide(other, decided_by="u9teach", answer="same", engine=world)
    assert e.value.code == "not_disputed"
    assert S.decide(first["item_id"], decided_by="u9teach", answer="same", engine=world)["answer"] == "same"
    with pytest.raises(S.ReviewError):
        S.decide(first["item_id"], decided_by="u9teach", answer="different", engine=world)
    assert S.disputes(group_id="g1", engine=world)["count"] == 0
    row = S.list_labels(group_id="g1", labeler=None, engine=world)["rows"][0]
    assert row["decision"]["answer"] == "same" and [x["answer"] for x in row["answers"]] == ["same", "different"]
    if "known_answer" in row:  # 已知答案题另给对错
        assert [x["correct"] for x in row["answers"]] == [True, False]
    # 标注不碰说法
    assert n_claims(world, "human.judgment") == 0 and n_claims(world, "drug.identity") == 0


def test_label_tables_are_append_only(world, tmp_path):
    S.refresh_items(engine=world, known_csv=known_csv(tmp_path))
    it = S.next_item(labeler="u1aaaa", group_id="g1", engine=world)["item_id"]
    S.answer(it, labeler="u1aaaa", group_id="g1", answer="same", note="", engine=world)
    for sql in ("UPDATE label_answers SET answer='different'", "DELETE FROM label_answers", "UPDATE label_items SET kind='x'", "DELETE FROM label_items"):
        with pytest.raises(DBAPIError), world.begin() as c:
            c.execute(text(sql))


def test_http_flow_and_auth(world, monkeypatch, tmp_path):
    monkeypatch.setattr(S, "_engine", lambda e=None: world)
    monkeypatch.setattr(S, "KNOWN_CSV", known_csv(tmp_path))
    monkeypatch.setattr(APP, "ATLAS_ADMIN_TOKEN", "t", raising=False)
    cl, h = TestClient(app), {"Authorization": "Bearer t"}
    assert cl.post("/api/assignments/claim", json={"task": "judgment", "assignee": "u111aaa", "group_id": "g1", "want": 1,
                   "candidates": [{"key": S.judgment_key("same_drug", A, B), "object_id": A, "other_id": B}]}, headers=h).json()["new"] == 1
    assert cl.get("/api/assignments?task=judgment&assignee=u111aaa").json()["keys"] == [S.judgment_key("same_drug", A, B)]
    body = {"kind": "same_drug", "payload": {"drug_a": A, "drug_b": B, "verdict": "same"}, "submitter": "u111aaa", "group_id": "g1", "note": "同一个", "reason_code": "same_id", "seconds": 17}
    assert cl.post("/api/judgments/submissions", json=body).status_code in (401, 503)  # 没口令
    assert cl.post("/api/judgments/submissions/1/approve", json={"decided_by": "u9teach"}).status_code in (401, 503)
    assert cl.post("/api/labels/items/refresh").status_code in (401, 503)
    assert cl.post("/api/judgments/submissions", json={**body, "submitter": "张三"}, headers=h).status_code == 422  # 人名进不来
    assert cl.post("/api/judgments/submissions", json={**body, "payload": {"drug_a": A}}, headers=h).status_code == 422
    assert cl.post("/api/judgments/submissions", json={**body, "object_id": "drug:dev_code:Z"}, headers=h).status_code == 400
    r = cl.post("/api/judgments/submissions", json=body, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "pending_teacher"
    assert cl.post("/api/judgments/submissions", json={**body, "submitter": "u222bbb"}, headers=h).status_code == 409
    lst = cl.get("/api/judgments/submissions?group_id=g1&status=pending_teacher").json()["rows"]
    assert lst[0]["submitter"] == "u111aaa" and set(lst[0]) >= {"id", "kind", "object_id", "other_id", "submitted_at", "status", "note", "decided_by",
                                                              "decided_at", "reject_reason"}
    assert cl.post(f"/api/judgments/submissions/{lst[0]['id']}/reject", json={"decided_by": "u9teach"}, headers=h).status_code == 422  # 驳回要理由
    assert cl.post(f"/api/judgments/submissions/{lst[0]['id']}/approve", json={"decided_by": "u9teach"}, headers=h).status_code == 200
    assert cl.post(f"/api/judgments/submissions/{lst[0]['id']}/approve", json={"decided_by": "u9teach"}, headers=h).status_code == 409
    # 标注
    assert cl.post("/api/labels/items/refresh", headers=h).json()["known_pairs"] == 2
    nx = cl.get("/api/labels/next?labeler=u1aaaa&group_id=g1").json()
    assert nx["item_id"] and "known_answer" not in nx
    assert cl.get("/api/labels/next?labeler=u2bbbb&group_id=g1").json()["item_id"] == nx["item_id"]  # 只差一人的先补，分给第二个人
    ans = {"labeler": "u1aaaa", "group_id": "g1", "answer": "same", "note": ""}
    assert cl.post(f"/api/labels/{nx['item_id']}", json=ans).status_code in (401, 503)
    assert cl.post(f"/api/labels/{nx['item_id']}", json=ans, headers=h).status_code == 200
    assert cl.post(f"/api/labels/{nx['item_id']}", json=ans, headers=h).status_code == 409
    assert cl.post(f"/api/labels/{nx['item_id']}", json={**ans, "labeler": "u2bbbb", "answer": "different"}, headers=h).status_code == 200
    assert cl.get("/api/labels/disputes?group_id=g1").json()["count"] == 1
    assert cl.post(f"/api/labels/{nx['item_id']}/decide", json={"decided_by": "u9teach", "answer": "same"}, headers=h).status_code == 200
    assert cl.get("/api/labels?group_id=g1&labeler=u1aaaa").json()["rows"][0]["decision"]["answer"] == "same"


# ---- 12-02 补四：依据、理由、四个选项、留痕、用时 ----------------------------------------------------------------


def test_evidence_lists_total_and_top_three_with_the_registry_words(world):
    from core_engine import evidence as E

    a, b = E.for_refs([A, B], engine=world)["evidence"]
    org = E.for_refs([ORG], engine=world)["evidence"][0]
    assert a["origin"] == "写法差一个字" and b["origin"] == "写法差一个字"  # 清单那行的来历说明放进两边
    assert a["trials_n"] == 2 and [t["nct"] for t in a["trials"]] == ["NCT02", "NCT01"]
    t = a["trials"][0]
    assert t["sponsor"] == "Alpha Pharma" and t["conditions"] == ["Cough", "Cold"] and t["phase"] == ["PHASE2"] and t["quote"] == "DrugA / DrugB"
    assert b["trials_n"] == 2 and org["trials_n"] == 3 and len(org["trials"]) == 3  # 前三个，总数另给


def test_both_sides_need_a_visible_origin_trials_or_the_listing_note(world):
    from core_engine import evidence as E

    C, D = "drug:dev_code:C", "drug:dev_code:D"
    with world.begin() as c:
        obj(c, C, "drug", "DrugC")
        obj(c, D, "drug", "DrugD")
    with pytest.raises(S.ReviewError) as e:  # 两边都没有
        sub_drug(world, a=C, b=D)
    assert e.value.code == "no_evidence" and e.value.status == 409
    with pytest.raises(S.ReviewError) as e:  # 一边有试验、一边什么都没有
        sub_drug(world, a=B, b=C)
    assert e.value.code == "no_evidence"
    with world.begin() as c:  # 来历说明只写了 DrugC 一边：说明放到 C 那边，D 仍然什么都没有
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.possibly_same', CAST(:v AS jsonb), 'registry')"),
                  {"s": C, "v": json.dumps({"object_id": D, "status": "待人核", "evidence": "受理表两条都写 DrugC"})})
    c_, d_ = E.for_refs([C, D], engine=world)["evidence"]
    assert c_["origin"] and not d_["origin"] and not E.all_visible([c_, d_])
    with pytest.raises(S.ReviewError):
        sub_drug(world, a=C, b=D)
    assert E.split_origin("名单写 MIL62，受理表写 MIL162", ["MIL62", "MIL162"]) == ["名单写 MIL62，受理表写 MIL162"] * 2
    assert E.split_origin("只写了 X", ["X", "Y"]) == ["只写了 X", None]
    assert E.split_origin("没有名字", ["X", "Y"]) == ["没有名字", "没有名字"]
    sub_drug(world)  # 两边有试验 + 说明的这一对能交


def test_same_needs_one_of_the_configured_reasons_and_other_needs_a_real_note(world):
    with pytest.raises(S.ReviewError) as e:
        sub_drug(world, reason=None)
    assert e.value.code == "reason_required"
    with pytest.raises(S.ReviewError) as e:
        sub_drug(world, reason="made_up")
    assert e.value.code == "reason_required"
    with pytest.raises(S.ReviewError) as e:  # 其他：备注太短
        S.submit(kind="same_drug", payload={"drug_a": A, "drug_b": B, "verdict": "same", "note": "嗯"}, object_id=None, other_id=None,
                 submitter="u111aaa", group_id="g1", note="嗯", expect_claim_id=None, reason_code="other", engine=world)
    assert e.value.code == "reason_note"
    out = sub_drug(world, reason="salt_form", seconds=42)
    row = S.list_submissions(group_id=None, submitter=None, status=None, engine=world)["rows"][0]
    assert row["id"] == out["id"] and row["reason_code"] == "salt_form" and row["seconds"] == 42
    assert {r["code"] for r in S.reasons()["same_reasons"]} >= {"same_id", "other"}


def test_unsure_and_not_a_drug_are_recorded_and_approving_writes_no_claim(world):
    before = n_claims(world)
    assign(world, "u111aaa")
    sid = S.submit(kind="same_drug", payload={"drug_a": A, "drug_b": B, "verdict": None, "note": "看不出"}, object_id=None, other_id=None,
                   submitter="u111aaa", group_id="g1", note="看不出", expect_claim_id=None, choice="unsure", engine=world)["id"]
    out = S.approve(sid, decided_by="u9teach", engine=world)
    assert out["status"] == "approved" and out["judgment_id"] is None and n_claims(world) == before
    row = S.list_submissions(group_id=None, submitter=None, status="approved", engine=world)["rows"][0]
    assert row["choice"] == "unsure" and row["reason_code"] is None
    with pytest.raises(S.ReviewError):  # 这不是药名只给药
        S.submit(kind="same_company", payload={"org_a": ORG, "org_b": ORG + "2", "verdict": None, "note": "x"}, object_id=None, other_id=None,
                 submitter="u111aaa", group_id="g1", note="x", expect_claim_id=None, choice="not_drug", engine=world)


def test_trail_and_object_state_carry_who_submitted_who_decided_and_when(world):
    from core_engine import judgments as J

    sid = sub_drug(world)["id"]
    S.approve(sid, decided_by="u9teach", engine=world)
    row = J.trail(engine=world)["rows"][0]
    assert row["submitted_by"] == "u111aaa" and row["decided_by"] == "u9teach" and row["submitted_at"] and row["decided_at"]
    st = J.object_state(A, engine=world)["active"][0]
    assert st["submitted_by"] == "u111aaa" and st["decided_by"] == "u9teach" and st["submitted_at"] and st["decided_at"]
    direct = J.apply("country", engine=world, org_id=ORG, country="CN", note="直接判", by="u9teach")
    assert J.trail(engine=world)["rows"][0]["submitted_by"] is None and direct["judgment_id"]


def test_labels_take_four_answers_and_seconds_and_the_item_view_shows_them(world, tmp_path):
    S.refresh_items(engine=world, known_csv=known_csv(tmp_path))
    it = S.next_item(labeler="u1aaaa", group_id="g1", engine=world)["item_id"]
    assert S.next_item(labeler="u2bbbb", group_id="g1", engine=world)["item_id"] == it
    S.answer(it, labeler="u1aaaa", group_id="g1", answer="not_drug", note="", seconds=9, engine=world)
    S.answer(it, labeler="u2bbbb", group_id="g1", answer="same", note="", seconds=21, engine=world)
    row = S.disputes(group_id="g1", engine=world)["rows"][0]
    assert [(x["answer"], x["seconds"]) for x in row["answers"]] == [("not_drug", 9), ("same", 21)]
    assert S.decide(it, decided_by="u9teach", answer="not_drug", engine=world)["answer"] == "not_drug"
    assert S.item_evidence_by_id(it, engine=world)["evidence"]


def test_first_batch_for_students_stops_at_tier_three(world, monkeypatch):
    rows = [{"kind": "drug_link", "object": {"id": f"drug:name:x{t}", "name": f"x{t}"}, "tier": t} for t in (0, 1, 3, 4, 4)]
    monkeypatch.setattr(S.judgments, "pending", lambda engine=None: {"rows": rows})
    items, st = S.pending_items(world)
    assert items == [] and st["drug_link_held_back"] == 2 and st["drug_link_no_pair"] == 3  # 候选没名字的 3 个另算；第 5 档 2 个压住


def test_an_item_goes_to_two_people_at_most_whatever_the_order(world, tmp_path):
    S.refresh_items(engine=world, known_csv=known_csv(tmp_path))
    firsts = [S.next_item(labeler=f"u{i}aaaa{i}", group_id="g1", engine=world)["item_id"] for i in range(1, 5)]
    assert len(set(firsts)) == 2 and sorted(firsts.count(x) for x in set(firsts)) == [2, 2]  # 两道题、每道两个人
    assert S.next_item(labeler="u5aaaa5", group_id="g1", engine=world)["item_id"] is None  # 没有可分的了
    with world.connect() as c:
        assert c.execute(text("SELECT max(n) FROM (SELECT count(*) n FROM review_assignments GROUP BY task, item_key) t")).scalar_one() == 2


def test_the_case_space_hyphen_reason_holds_only_when_the_writings_are_the_same_once_squashed(world):
    assert S.squash("MIL-162 ") == S.squash("mil 162") == "mil162" and S.squash("MIL162") != S.squash("MIL62")
    with pytest.raises(S.ReviewError) as e:  # DrugA、DrugB 差一个字母：这条理由选不了
        sub_drug(world, reason="case_space_hyphen")
    assert e.value.status == 422 and e.value.code == "reason_mismatch"
    with world.begin() as c:
        obj(c, "drug:dev_code:HRS-1", "drug", "HRS-1")
        obj(c, "drug:dev_code:hrs1", "drug", "hrs 1")
        trial(c, "NCT09", sponsor=ORG, drugs=["drug:dev_code:HRS-1", "drug:dev_code:hrs1"], conds=["X"], phase=["PHASE1"], quote="HRS-1")
    assert sub_drug(world, a="drug:dev_code:HRS-1", b="drug:dev_code:hrs1", reason="case_space_hyphen")["status"] == "pending_teacher"


def test_the_listing_note_is_found_even_when_the_mirror_claim_of_a_revoked_judgment_is_the_latest(world):
    from core_engine import evidence as E

    with world.begin() as c:  # 撤销后另一个方向留下一条没有说明的“已撤销”，是最新的一条
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.possibly_same', CAST(:v AS jsonb), 'reviewed')"),
                  {"s": B, "v": json.dumps({"object_id": A, "status": "已撤销", "restored_by": 1})})
    a, b = E.for_refs([A, B], engine=world)["evidence"]
    assert a["origin"] == "写法差一个字" and b["origin"] == "写法差一个字"
