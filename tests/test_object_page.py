"""object_page（M59）：不碰数据库的部分——说法值写成人话、对象编号的提取、说法名的中文名表、接口的错误处理。"""
import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import object_page as router_mod
from core_engine import object_page as op


def test_render_hides_internal_codes():
    assert op.render("reg.list", "btd") == "突破性治疗药物名单"
    assert op.render("org.country", {"country": "CN", "model": "x", "reason": "r"}) == "中国"
    assert op.render("trial.test_drugs", {"drugs": [{"name": "D3S-001", "object_id": "drug:dev_code:D3S001"}, {"name": "Cisplatin", "object_id": "drug:name:cisplatin"}]}) == "D3S-001、Cisplatin"
    assert op.render("app.drug", {"name": "注射用YL202", "object_id": "drug:dev_code:YL202"}) == "注射用YL202"
    assert op.render("reg.drug", {"via": ["dev_code"], "name": "D3S-001", "object_id": "drug:dev_code:D3S001"}) == "D3S-001"
    assert op.render("app.companies", ["甲公司", "乙公司"]) == "甲公司、乙公司"
    assert "object_id" not in op.render("x.unknown", {"object_id": "drug:name:a", "model": "m", "country_method": "model", "v": "值"})


def test_object_ids_in_finds_nested_ids():
    v = {"drugs": [{"name": "a", "object_id": "drug:name:a"}, {"name": "b", "object_id": "drug:name:b"}], "x": {"object_id": "org:registry_name:c"}}
    assert op.object_ids_in(v) == ["drug:name:a", "drug:name:b", "org:registry_name:c"]
    assert op.object_ids_in("plain") == []


def test_labels_and_methods():
    assert op.label_of("app.accept_date") == ("受理日期", "受理")
    assert op.label_of("zzz.unknown") == ("其他记录", "其他")  # 没有中文名的说法不露英文代号
    assert op.method_label("model") == "模型判的"
    assert op.method_label("registry", {"via": ["dev_code"]}) == "程序按规则认的"
    assert op.method_label("registry", "x") == "官方登记"
    assert op.method_label("reviewed") == "人复核的"


def test_scope_for_object_and_for_company_name():
    where, params = op._scope("drug:dev_code:YL202")
    assert "c.predicate = ANY(:rp)" in where and params["lk"] == '%"drug:dev\_code:YL202"%'
    assert set(params["rp"]) == set(op.REF_PREDICATES)
    where, params = op._scope(op.NAME_ORG + "苏州宜联生物医药有限公司")
    assert "app.companies" in where and params["nl"] == "%苏州宜联生物医药有限公司%"


def test_like_escapes_wildcards():
    assert op._like("a_b%c") == "a\_b\%c"


def test_every_listed_predicate_has_known_group():
    assert {g for _, g in op.PREDICATES.values()} <= set(op.GROUP_ORDER)
    assert op.OTHER[1] in op.GROUP_ORDER


def make_client(monkeypatch, **fns):
    for name, fn in fns.items():
        monkeypatch.setattr(op, name, fn)
    app = FastAPI()
    app.include_router(router_mod.router)
    return TestClient(app, raise_server_exceptions=False)


def test_routes(monkeypatch):
    c = make_client(monkeypatch, search=lambda q, limit: {"query": q, "exact": None, "candidates": []},
                    page=lambda ref, block, group, cursor, limit: None if ref == "drug:name:none" else {"ref": ref})
    assert c.get("/api/object-page/search", params={"q": "YL202"}).json()["query"] == "YL202"
    assert c.get("/api/object-page/object", params={"ref": "drug:name:none"}).status_code == 404
    assert c.get("/api/object-page/object", params={"ref": "drug:name:x"}).json() == {"ref": "drug:name:x"}
    assert c.get("/api/object-page/object", params={"ref": "x"}).status_code == 422  # 太短


def test_route_errors_do_not_leak_text(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("postgresql://user:secret@host/db")
    c = make_client(monkeypatch, search=boom, page=boom)
    for r in (c.get("/api/object-page/search", params={"q": "ab"}), c.get("/api/object-page/object", params={"ref": "drug:name:abc"})):
        assert r.status_code == 503 and "secret" not in r.text and "postgresql" not in r.text


def test_canon_compares_lists_as_sets():
    a = {"drugs": [{"name": "D3S-001", "object_id": "drug:dev_code:D3S001"}, {"name": "Cisplatin", "object_id": "drug:name:cisplatin"}]}
    b = {"drugs": [{"name": "cisplatin", "object_id": "drug:name:cisplatin"}, {"name": "D3S-001", "object_id": "drug:name:d3s 001"}, {"name": "Cisplatin", "object_id": "x"}]}
    assert op.canon(a) == op.canon(b)  # 同一组药，顺序、大小写、重复不同
    assert op.canon(["Japan", "China"]) == op.canon(["china", "japan", "China"])
    assert op.canon(["Japan"]) != op.canon(["Japan", "China"])
    assert op.canon("招募中") != op.canon("已完成")


def test_conditions_fall_back_to_the_registry_wording():
    row = {"claim_id": 1, "subject_id": "x", "predicate": "trial.conditions", "value": [], "method": "registry", "version_id": "v", "quote": "KRAS P.G12C",
           "event_date": None, "source_date": None, "created_at": None}
    assert op._claim_row(row, True, {})["text"] == "KRAS P.G12C"
    assert op._claim_row({**row, "quote": ""}, True, {})["text"] == "（登记上没写）"
    got = op._claim_row({**row, "predicate": "trial.site_countries", "value": ["Japan", "China"]}, True, {})
    assert got["parts"] == ["Japan", "China"]
