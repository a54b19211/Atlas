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
        obj(c, ORG, "org", "Alpha Pharma")
        c.execute(text("INSERT INTO atlas_sponsors (name_norm, name, country, country_method, needs_review) VALUES ('alpha pharma', 'Alpha Pharma', 'CN', 'model', TRUE)"))
        for d in "AB":
            obj(c, f"drug:dev_code:{d}", "drug", f"Drug{d}")
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, 'drug.possibly_same', CAST(:v AS jsonb), 'registry')"),
                  {"s": A, "v": json.dumps({"object_id": B, "status": "待人核", "evidence": "写法差一个字"})})
    return engine


def sub_drug(eng, who="u111aaa", a=A, b=B, **kw):
    return S.submit(kind="same_drug", payload={"drug_a": a, "drug_b": b, "verdict": "same", "note": "同一个"}, object_id=None, other_id=None,
                    submitter=who, group_id="g1", note="同一个", expect_claim_id=kw.get("expect"), engine=eng)


def test_submit_writes_no_claims_and_blocks_a_second_pending_on_same_pair(world):
    before = n_claims(world)
    out = sub_drug(world)
    assert out["status"] == "pending_teacher" and n_claims(world) == before
    with pytest.raises(S.ReviewError) as e:
        sub_drug(world, who="u222bbb")
    assert e.value.status == 409
    with pytest.raises(S.ReviewError) as e:  # 成对不分先后
        sub_drug(world, who="u222bbb", a=B, b=A)
    assert e.value.status == 409
    assert S.list_submissions(group_id="g1", submitter=None, status="pending_teacher", engine=world)["count"] == 1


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
    sid = S.submit(kind="country", payload={"org_id": ORG, "country": "CN", "note": "n"}, object_id=ORG, other_id=None, submitter="u111aaa",
                   group_id="g1", note="n", expect_claim_id=None, engine=world)["id"]
    before = n_claims(world)
    assert S.reject(sid, decided_by="u9teach", reason="证据不足", engine=world)["status"] == "rejected"
    assert n_claims(world) == before
    row = S.list_submissions(group_id="g1", submitter=None, status="rejected", engine=world)["rows"][0]
    assert row["reject_reason"] == "证据不足" and row["decided_by"] == "u9teach"
    with pytest.raises(S.ReviewError):
        S.approve(sid, decided_by="u9teach", engine=world)
    S.approve(S.submit(kind="country", payload={"org_id": ORG, "country": "CN", "note": "n"}, object_id=None, other_id=None, submitter="u111aaa",
                       group_id="g1", note="n", expect_claim_id=None, engine=world)["id"], decided_by="u9teach", engine=world)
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
    assert r1["added"] == 3 and r1["known_pairs"] == 2 and r1["pending_items"] == 1 and r2["added"] == 0 and r2["total"] == 3
    # u1 拿到题：不带已知答案
    first = S.next_item(labeler="u1aaaa", group_id="g1", engine=world)
    assert set(first) == {"item_id", "a", "b", "remaining"} and first["remaining"] == 3
    assert "known_answer" not in json.dumps(first)
    S.answer(first["item_id"], labeler="u1aaaa", group_id="g1", answer="same", note="", engine=world)
    with pytest.raises(S.ReviewError) as e:  # 同一人同一题只能一次
        S.answer(first["item_id"], labeler="u1aaaa", group_id="g1", answer="different", note="", engine=world)
    assert e.value.status == 409
    assert S.next_item(labeler="u1aaaa", group_id="g1", engine=world)["item_id"] != first["item_id"]
    # u2 先补只差一人的那道
    assert S.next_item(labeler="u2bbbb", group_id="g1", engine=world)["item_id"] == first["item_id"]
    S.answer(first["item_id"], labeler="u2bbbb", group_id="g1", answer="different", note="像不同的", engine=world)
    with pytest.raises(S.ReviewError) as e:  # 满两人
        S.answer(first["item_id"], labeler="u3cccc", group_id="g2", answer="same", note="", engine=world)
    assert e.value.code == "item_full"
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
    body = {"kind": "same_drug", "payload": {"drug_a": A, "drug_b": B, "verdict": "same"}, "submitter": "u111aaa", "group_id": "g1", "note": "同一个"}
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
    ans = {"labeler": "u1aaaa", "group_id": "g1", "answer": "same", "note": ""}
    assert cl.post(f"/api/labels/{nx['item_id']}", json=ans).status_code in (401, 503)
    assert cl.post(f"/api/labels/{nx['item_id']}", json=ans, headers=h).status_code == 200
    assert cl.post(f"/api/labels/{nx['item_id']}", json=ans, headers=h).status_code == 409
    assert cl.post(f"/api/labels/{nx['item_id']}", json={**ans, "labeler": "u2bbbb", "answer": "different"}, headers=h).status_code == 200
    assert cl.get("/api/labels/disputes?group_id=g1").json()["count"] == 1
    assert cl.post(f"/api/labels/{nx['item_id']}/decide", json={"decided_by": "u9teach", "answer": "same"}, headers=h).status_code == 200
    assert cl.get("/api/labels?group_id=g1&labeler=u1aaaa").json()["rows"][0]["decision"]["answer"] == "same"
