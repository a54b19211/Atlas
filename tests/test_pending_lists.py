"""T1-03：取清单不再"先截前 N 行再筛"。给谁、哪种题在 atlas 这边筛好（judgments.for_audience），真要截断就说还有多少没给（cut）；
认药题一次只答 20 个，没答的列出来（not_answered）。不连库：纯函数，路由用假的引擎。"""
from contextlib import contextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core_engine import judgments as J


def _rows():
    rows = [{"kind": "country", "object": {"id": f"org:c{i}"}} for i in range(5)]
    rows += [{"kind": "same_company", "object": {"id": f"org:k{i}"}} for i in range(2)]
    rows += [{"kind": "not_drug_name", "object": {"id": f"drug:n{i}"}} for i in range(7)]
    rows += [{"kind": "same_drug", "object": {"id": "drug:a"}}]
    rows += [{"kind": "drug_link", "object": {"id": f"drug:t{t}_{i}"}, "tier": t} for t in range(5) for i in range(3)]
    rows += [{"kind": "drug_link", "object": {"id": f"drug:code{t}"}, "tier": t, "teacher_only": True} for t in (1, 4)]
    return rows


def test_student_rows_are_the_four_kinds_tiers_zero_to_three_and_nothing_teacher_only():
    got = J.for_audience(_rows(), "student")
    assert {r["kind"] for r in got} == {"country", "not_drug_name", "same_drug", "drug_link"}
    assert all(r.get("tier", 0) <= 3 and not r.get("teacher_only") for r in got)
    assert sum(r["kind"] == "drug_link" for r in got) == 4 * 3


def test_teacher_only_rows_are_those_of_any_tier():
    assert [r["object"]["id"] for r in J.for_audience(_rows(), "teacher_only")] == ["drug:code1", "drug:code4"]


def test_every_row_of_the_database_lands_in_exactly_one_place():
    """对数：库里每一行要么给学生、要么只给老师、要么是还没开放的（认药第 4 档、同一家公司），一行不少、一行不重。"""
    rows = _rows()
    student, teacher = J.for_audience(rows, "student"), J.for_audience(rows, "teacher_only")
    rest = [r for r in rows if r["kind"] == "same_company" or (r["kind"] == "drug_link" and r["tier"] == 4 and not r.get("teacher_only"))]
    ids = [r["object"]["id"] for r in student + teacher + rest]
    assert sorted(ids) == sorted(r["object"]["id"] for r in rows) and len(ids) == len(set(ids))


def test_no_audience_is_everything_and_a_wrong_one_is_refused():
    assert J.for_audience(_rows(), None) == _rows()
    try:
        J.for_audience(_rows(), "everyone")
    except J.JudgmentError as exc:
        assert exc.code == "bad_audience"
    else:
        raise AssertionError("bad audience accepted")


def test_cut_says_how_many_are_left_and_where_the_next_page_starts():
    rows = list(range(25))
    page, more = J.cut(rows, 0, 10)
    assert page == list(range(10)) and more == {"total": 25, "offset": 0, "returned": 10, "remaining": 15, "next_offset": 10}
    page, more = J.cut(rows, 20, 10)
    assert page == list(range(20, 25)) and more["remaining"] == 0 and more["next_offset"] is None
    page, more = J.cut(rows)  # no limit: the whole list
    assert len(page) == 25 and more["remaining"] == 0


def test_drug_link_answers_twenty_and_names_the_ones_it_did_not(monkeypatch):
    from api.routers import judgment_review as R
    from core_engine import drug_link_view as D

    class Engine:
        @contextmanager
        def connect(self):
            yield object()

    monkeypatch.setattr("db.session.get_engine", lambda: Engine())
    monkeypatch.setattr(D, "view", lambda conn, oid: {"name": oid, "ok": True, "candidates": [], "spelling_side": {}})
    monkeypatch.setattr(J, "spelling_followers", lambda conn, oid, parsed: [])
    app = FastAPI()
    app.include_router(R.evidence)
    ids = [f"drug:x{i}" for i in range(23)]
    got = TestClient(app).get("/api/judgments/drug-link", params={"objects": ",".join(ids)}).json()
    assert [r["object_id"] for r in got["rows"]] == ids[:20]
    assert got["remaining"] == 3 and got["not_answered"] == ids[20:]
