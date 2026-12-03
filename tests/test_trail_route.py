"""留痕接口补两类：link_drug、name_check 能按类查，别的类 422（不连库：留痕函数换成假的）。"""
from fastapi.testclient import TestClient

from api.main import app
from api.routers import judgments as R


def test_trail_route_takes_link_drug_and_name_check(monkeypatch):
    asked = []
    monkeypatch.setattr(R.judgments, "trail", lambda **kw: asked.append(kw["kind"]) or {"rows": [], "next": None})
    c = TestClient(app)
    for kind in ("country", "same_drug", "same_company", "link_drug", "name_check"):
        assert c.get("/api/judgments/trail", params={"kind": kind}).status_code == 200, kind
    assert asked == ["country", "same_drug", "same_company", "link_drug", "name_check"]
    assert c.get("/api/judgments/trail", params={"kind": "drug_link"}).status_code == 422
