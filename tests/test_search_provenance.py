"""找对象改成先等值后模糊、出处每行带原件版本（2 号线 atlas-搜索和出处版本）。不连库：SQL 交给一个按片段回话的假连接。"""
from collections import namedtuple
from contextlib import contextmanager
from datetime import date

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import object_page as page_router
from api.routers import objects as objects_router
from core_engine import applications, graph_query, object_page as op, provenance, regulatory


# ── 假连接：按 SQL 里的片段给结果，记下跑过哪些 SQL ─────────────────────────
class Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return Result([r if isinstance(r, dict) else r._asdict() for r in self.rows])

    def all(self):
        return list(self.rows)

    def first(self):
        return self.rows[0] if self.rows else None

    def scalar(self):
        r = self.first()
        if r is None:
            return None
        return next(iter(r.values())) if isinstance(r, dict) else r[0]

    def __iter__(self):
        return iter(self.rows)


class FakeConn:
    def __init__(self, answers):
        self.answers, self.sql = answers, []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.sql.append(sql)
        for frag, rows in self.answers:
            if frag in sql:
                return Result(rows(params) if callable(rows) else rows)
        return Result([])

    @contextmanager
    def begin_nested(self):
        yield self


class FakeEngine:
    def __init__(self, conn):
        self.conn = conn

    @contextmanager
    def begin(self):
        yield self.conn

    connect = begin


def objects_table(known: dict):
    """atlas_objects 主键查：known = {编号: (类别, 名字)}。"""
    def rows(params):
        ids = params.get("k") or params.get("i") or []
        if "k" in params:
            return [{"object_id": i, "kind": known[i][0], "name": known[i][1]} for i in ids if i in known]
        return [(i, known[i][1]) for i in ids if i in known]
    return rows


HENGRUI = {"name_cn": "江苏恒瑞医药股份有限公司", "name_en": "Jiangsu Hengrui Pharmaceuticals Co.,Ltd.", "aliases": ["恒瑞医药"],
           "exchange": "SSE", "code": "600276", "subsidiaries": []}


# ── 编号规范化 ───────────────────────────────────────────────────────
def test_dev_code_written_any_way_lands_on_the_same_key():
    for q in ("D3S-001", "d3s 001", "D3S001", "Ｄ３Ｓ－００１", "D3S–001"):
        assert "drug:dev_code:D3S001" in op._exact_keys(q), q
    assert "trial:nct:NCT05410145" in op._exact_keys("nct 05410145")
    assert "application:cde_accept:CXHL2200391" in op._exact_keys("cxhl2200391")
    assert not any(k.startswith("drug:dev_code:") for k in op._exact_keys("恒瑞"))  # 中文不当代号


def test_stock_code_and_listed_names_come_from_the_listed_file():
    by_code = op.listed_keys("600276", [HENGRUI])
    refs = [r for r, _ in by_code]
    assert "org:registry_name:jiangsu hengrui pharmaceuticals" in refs
    assert op.NAME_ORG + "江苏恒瑞医药股份有限公司" in refs
    assert all("股票代码" in by for _, by in by_code)
    assert [r for r, _ in op.listed_keys("恒瑞医药", [HENGRUI])] == refs  # 简称
    assert op.listed_keys("600277", [HENGRUI]) == [] and op.listed_keys("恒瑞", [HENGRUI]) == []  # 不做模糊


def test_a_stock_code_is_never_fuzzy_matched_by_its_digits():
    hk = {"name_cn": "华领医药", "name_en": "Hua Medicine", "aliases": [], "exchange": "HKEX", "code": "02552", "subsidiaries": []}
    assert op.fuzzy_terms("02552", [hk]) == ["华领医药"]  # 不拿 02552 去撞登记号、受理号
    assert op.fuzzy_terms("恒瑞医药", [HENGRUI]) == ["恒瑞医药", "江苏恒瑞医药股份有限公司"]
    assert op.fuzzy_terms("ABCD", [HENGRUI]) == ["ABCD"]


def test_decide_says_which_of_the_cases_it_is():
    assert op.decide(["drug:dev_code:D3S001"], []) == "found"
    assert op.decide(["drug:dev_code:D3S001", "drug:dev_code:D3S001"], []) == "found"  # 并过来的算一个
    assert op.decide(["drug:name:a", "org:registry_name:a"], []) == "ambiguous"
    assert op.decide([], [{"ref": "name-org:甲"}]) == "not_confirmed"
    assert op.decide([], []) == "not_found"


def test_history_dates_are_not_answered_with_today():
    today = date(2026, 12, 2)
    assert op.is_history("2026-06-01", today) and op.is_history("不是日期", today)
    assert not op.is_history("2026-12-02", today) and not op.is_history("2026-12-01", today) and not op.is_history(None, today)
    got = op.search("D3S-001", business_date="2020-01-01", engine=object())  # 不碰库
    assert got["status"] == "history_closed" and got["candidates"] == [] and "还没开放" in got["status_label"]


def test_about_count_sql_uses_containment_not_a_regex_over_every_claim():
    sql, params = op.about_count_sql(["drug:dev_code:D3S001", "org:registry_name:d3 bio wuxi", "application:cde_accept:CXHL2200391"])
    assert "~" not in sql and sql.count("count(*) FILTER") == 5  # 每个对象一列；药和公司多一段大说法
    assert params["j0"] == '{"drugs": [{"object_id": "drug:dev_code:D3S001"}]}'
    assert params["j1"] == '{"object_id": "org:registry_name:d3 bio wuxi"}'
    assert params["l0"] == '%"drug:dev\\_code:D3S001"%'
    assert set(params["preds"]) == set(op.SMALL_REF) | {"trial.test_drugs", "trial.sponsor"}
    _, only_app = op.about_count_sql(["application:cde_accept:X1"])
    assert set(only_app["preds"]) == set(op.SMALL_REF)  # 只有受理号时不扫试验那两类


# ── search 走一遍（假库）────────────────────────────────────────────
def run_search(q, known, extra=(), listed_rows=()):
    conn = FakeConn([("SELECT object_id, kind, name FROM atlas_objects WHERE object_id = ANY(:k)", objects_table(known)),
                     ("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:i)", objects_table(known)),
                     *extra])
    return op.search(q, engine=FakeEngine(conn), listed_rows=list(listed_rows)), conn


def test_dev_code_is_found_by_equality_without_any_scan():
    known = {"drug:dev_code:D3S001": ("drug", "D3S-001"), "drug:name:d3s 001": ("drug", "D3S-001")}
    identity = ("predicate = 'drug.identity'", [("drug:name:d3s 001", {"status": "matched", "anchor": {"type": "object", "object_id": "drug:dev_code:D3S001"}}),
                                                ("drug:dev_code:D3S001", {"status": "human", "anchor": {"type": "human"}})])
    counts = ("count(*) FILTER", [(7,)])
    own = ("SELECT subject_id, count(*) FROM atlas_claims WHERE subject_id", [("drug:dev_code:D3S001", 2)])
    got, conn = run_search("D3S-001", known, [identity, counts, own])
    assert got["status"] == "found" and got["exact"] == {"ref": "drug:dev_code:D3S001"}
    assert [c["ref"] for c in got["candidates"]] == ["drug:dev_code:D3S001"]  # 并进来的那个不另列
    c = got["candidates"][0]
    assert c["nature"] == "事实" and c["claim_count"] == 9 and "研发代号" in c["matched_by"] and "待人核" in c["note"]
    ran = "\n".join(conn.sql)
    assert "ILIKE" not in ran and "value::text ~" not in ran  # 等值对上就不模糊、不用正则
    assert conn.sql[0] == "SET TRANSACTION READ ONLY"


def test_two_different_exact_objects_are_left_for_a_person_to_pick():
    known = {"drug:name:abc": ("drug", "ABC"), "org:registry_name:abc": ("org", "ABC")}
    got, _ = run_search("ABC", known)
    assert got["status"] == "ambiguous" and got["exact"] is None and len(got["candidates"]) == 2
    assert "不替你挑" in got["status_label"]


def test_nothing_equal_falls_back_to_a_bounded_fuzzy_search_and_says_not_confirmed():
    fuzzy = ("FROM atlas_objects WHERE name ILIKE", [{"object_id": "drug:name:abcdef", "kind": "drug", "name": "ABCDEF", "id_scheme": "name", "id_value": "abcdef", "rn": 1}])
    got, conn = run_search("ABCD", {}, [fuzzy])
    assert got["status"] == "not_confirmed" and got["exact"] is None
    assert got["candidates"][0]["nature"] == "线索"
    assert any("LIMIT 80" in s for s in conn.sql)


def test_nothing_at_all_is_not_found():
    got, _ = run_search("ZZZZ", {})
    assert got["status"] == "not_found" and got["candidates"] == [] and got["status_label"] == "库里没有"


def test_stock_code_opens_the_listed_company_object_and_lists_its_chinese_name_page():
    known = {"org:registry_name:jiangsu hengrui pharmaceuticals": ("org", "Jiangsu Hengrui Pharmaceuticals Co., Ltd.")}
    name_page = ("value @> CAST(:arr AS jsonb)", [(12,)])
    got, _ = run_search("600276", known, [name_page], [HENGRUI])
    assert got["status"] == "found" and got["exact"] == {"ref": "org:registry_name:jiangsu hengrui pharmaceuticals"}
    refs = [c["ref"] for c in got["candidates"]]
    assert op.NAME_ORG + "江苏恒瑞医药股份有限公司" in refs


def test_chinese_company_name_that_is_not_an_object_says_not_confirmed():
    name_page = ("value @> CAST(:arr AS jsonb)", [(3,)])
    got, _ = run_search("德昇济医药（无锡）有限公司", {}, [name_page])
    assert got["status"] == "not_confirmed"
    first = got["candidates"][0]
    assert first["ref"] == op.NAME_ORG + "德昇济医药（无锡）有限公司" and first["claim_count"] == 3 and "还不是对象" in first["matched_by"]


def test_counting_that_runs_out_of_time_only_marks_the_count_partial():
    class SlowConn(FakeConn):
        def execute(self, stmt, params=None):
            if "count(*) FILTER" in str(stmt):
                raise TimeoutError("canceling statement due to statement timeout")
            return super().execute(stmt, params)

    conn = SlowConn([("SELECT subject_id, count(*) FROM atlas_claims WHERE subject_id", [("drug:name:x1", 4)])])
    counts, partial = op.claim_counts(conn, ["drug:name:x1", "trial:nct:NCT1"])
    assert counts == {"drug:name:x1": 4, "trial:nct:NCT1": 0} and partial == {"drug:name:x1"}


# ── 出处：版本号 ─────────────────────────────────────────────────────
def test_provenance_never_leaves_the_version_blank():
    assert provenance.label("d19781d7761e4949c3253e") == "d19781d7761e"
    assert provenance.label("") == provenance.label(None) == "版本未知"
    row = provenance.stamp({"version_id": ""})
    assert row == {"version_id": None, "version_label": "版本未知"}
    assert provenance.unknown_count([row, {"version_id": "v1"}]) == 1


R = namedtuple("R", "subject_id predicate value source_date claim_id version_id")


def test_regulatory_rows_carry_record_version_and_each_field_version():
    oid = "regulatory:cde_list:btd:ba4a6493"
    rows = [R(oid, "reg.list", "btd", date(2026, 5, 13), 1, "v1"), R(oid, "reg.stage", "拟纳入", None, 2, "v1"),
            R(oid, "reg.drug", {"object_id": "drug:dev_code:D3S001", "name": "D3S-001"}, None, 3, "v1"),
            R(oid, "reg.stage", "已纳入", None, 9, "v2")]
    (row,) = regulatory.bundle_rows(rows, [oid])
    assert row["version_id"] == "v2" and row["version_label"] == "v2"  # 最新那条说法出自的版本
    assert row["source_id"] == "cde_gs" and row["source_record_id"] == "ba4a6493"
    assert row["field_versions"]["stage"]["version_id"] == "v2" and row["field_versions"]["list"]["version_id"] == "v1"
    assert row["stage"] == "已纳入" and row["drugs"][0]["object_id"] == "drug:dev_code:D3S001" and row["source_date"] == "2026-05-13"
    (bare,) = regulatory.bundle_rows([R("regulatory:fda_list:x", "reg.list", "fda_crl", None, 1, None)], ["regulatory:fda_list:x"])
    assert bare["version_id"] is None and bare["version_label"] == "版本未知" and bare["source_id"] is None


def test_application_rows_carry_versions():
    row = applications.list_row("application:cde_accept:CXHL2200391", {"app.drug_name": "D3S-001胶囊", "app.accept_date": "2022-06-16"},
                                {"app.drug_name": "v7", "app.accept_date": None}, "v7")
    assert row["version_id"] == "v7" and row["accept_no"] == "CXHL2200391"
    assert row["field_versions"]["accept_date"]["version_label"] == "版本未知" and row["field_versions"]["drug_name"]["version_id"] == "v7"
    assert applications.list_row("application:cde_accept:X", {}, None, None)["version_label"] == "版本未知"


def test_graph_steps_get_the_version_of_their_claim():
    body = {"peers": [{"steps": [{"rel": "TESTS", "ref": "claim:11"}, {"rel": "TARGETS", "ref": "skel:1:9"}]}]}
    assert graph_query.step_claim_ids(body) == [11]
    graph_query.stamp_steps(body, {11: "v11"})
    a, b = body["peers"][0]["steps"]
    assert a["version_id"] == "v11" and b["version_label"] == "版本未知"

    conn = FakeConn([("SELECT claim_id, version_id FROM atlas_claims", [(11, "v11")])])
    info = {"not_connected": [], "build_id": 1, "built_at": "x", "skeleton": "s", "skeleton_license": "l"}
    out = graph_query.attach_versions(FakeEngine(conn), info, {"peers": [{"steps": [{"rel": "TESTS", "ref": "claim:11"}, {"rel": "X", "ref": "skel:1"}]}]}, [])
    assert out["version_unknown"] == 1 and out["peers"][0]["steps"][0]["version_id"] == "v11"


def test_object_page_block_keeps_version_and_position():
    claim = {"claim_id": 5, "subject_id": "trial:nct:NCT1", "predicate": "trial.test_drugs", "value": {"drugs": []}, "method": "registry",
             "version_id": "v5", "quote": "", "event_date": None, "source_date": None, "created_at": None}
    model = {**claim, "claim_id": 4, "predicate": "drug.identity", "value": {}, "method": "model", "version_id": None}
    conn = FakeConn([("GROUP BY 1", [("trial.test_drugs", 1), ("drug.identity", 1)]),
                     ("ORDER BY c.claim_id DESC LIMIT :n", [claim, model]),
                     ("SELECT object_id, name FROM atlas_objects", [("trial:nct:NCT1", "试验一")])])
    sources = lambda vids: {"v5": {"title": "t", "url": "u", "published_at": None, "first_seen_at": None, "source_id": "clinicaltrials", "source_record_id": "NCT1"}}  # noqa: E731
    out = op._block(conn, "drug:x", "c.predicate = ANY(:rp)", {}, False, False, "试验", None, 20, [], sources)
    first = out["items"][0]
    assert first["version_id"] == "v5" and first["version_label"] == "v5" and first["position"] == "试验药"
    assert first["source"]["source_record_id"] == "NCT1"
    assert out["version_unknown"] == sum(1 for i in out["items"] if i["version_label"] == "版本未知")
    page = {"claims": {"own": {"items": [{"version_id": None}]}, "about": out, "conflicts": [{"items": [{"version_id": "v"}]}]},
            "timeline": [{"version_id": None}]}
    assert op.page_provenance(page)["version_unknown"] == 2 + out["version_unknown"]


# ── 接口 ─────────────────────────────────────────────────────────────
def test_regulatory_routes_count_unknown_versions(monkeypatch):
    monkeypatch.setattr(regulatory, "of_drug", lambda oid: [{"object_id": "r1", "version_id": "v1"}, {"object_id": "r2", "version_id": None}])
    app = FastAPI()
    app.include_router(objects_router.router)
    got = TestClient(app).get("/api/objects/drugs/drug:dev_code:D3S001/regulatory").json()
    assert got["version_unknown"] == 1 and got["unknown_label"] == "版本未知" and len(got["regulatory"]) == 2


def test_search_route_passes_dates_only_when_given(monkeypatch):
    seen = {}

    def fake(q, limit, **kw):
        seen.update(kw)
        return {"query": q}
    monkeypatch.setattr(op, "search", fake)
    app = FastAPI()
    app.include_router(page_router.router)
    c = TestClient(app)
    c.get("/api/object-page/search", params={"q": "D3S-001"})
    assert seen == {}
    c.get("/api/object-page/search", params={"q": "D3S-001", "business_date": "2020-01-01"})
    assert seen == {"business_date": "2020-01-01", "known_date": None}
