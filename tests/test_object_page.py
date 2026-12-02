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



def test_company_claims_render_without_internal_codes():
    """T1-05 写的公司说法：写成人话，不露写的人、批次号、内部键、对象编号前缀；目录集角色这类多值说法不当“前后说法不一样”。"""
    role = {"by": "pm-line2", "key": "生产企业|国药准字H1", "role": "生产企业", "approval_no": "国药准字H1", "product": "尼莫地平片",
            "product_object_id": "product:approval_cn:国药准字H1", "url": "https://x", "version_id": "abc", "batch": "T1-05-x", "status": "matched",
            "valid": {"from": "未知", "to": "未知"}}
    assert op.render("org.catalog_role", role) == "生产企业：尼莫地平片（国药准字H1）"
    assert op.render("org.catalog_role", {**role, "status": "revoked"}) == "已撤销"
    assert op.render("org.listing", {"exchange": "SZSE", "code": "000756", "level": "硬编号", "by": "pm-line2"}) == "深交所 000756（硬编号）"
    member = op.render("org.member_of", {"group": {"object_id": "org:cn_name:甲公司"},
                                         "valid": {"from": "未知", "to": {"not_before": "2024-10-29", "not_after": "2024-12-31"}}})
    assert member == "属于 甲公司；生效：起 未知，止 不早于 2024-10-29、不晚于 2024-12-31"
    assert op.render("org.batch_state", {"by": "pm-line2", "batch": "T1-05-x", "state": "created"}) == "按批次新建"
    assert op.label_of("org.catalog_role") == ("目录集里的角色", "目录集角色")
    for p in ("org.catalog_role", "org.listing", "org.batch_state"):
        assert p in op.MULTI_VALUED
    shown = op.render("zzz.unknown", role)
    assert "pm-line2" not in shown and "T1-05-x" not in shown and "product:approval_cn" not in shown
