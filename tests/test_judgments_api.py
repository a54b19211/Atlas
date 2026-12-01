"""api/routers/judgments.py（M60）：写口要管理员口令、读口不要；入参不合法在进库之前就拒。不连库。"""
from fastapi.testclient import TestClient

from api.main import app
from config.settings import APP

client = TestClient(app)
BODY = {"org_id": "org:registry_name:x", "country": "CN", "note": "n"}


def test_write_endpoints_refuse_without_the_admin_token():
    for path, body in (("/api/judgments/country", BODY), ("/api/judgments/revoke", {"judgment_id": 1, "note": "n"}),
                       ("/api/judgments/same-drug", {"drug_a": "drug:a:b", "drug_b": "drug:a:c", "verdict": "same", "note": "n"})):
        assert client.post(path, json=body).status_code in (401, 503)
        assert client.post(path, json=body, headers={"Authorization": "Bearer wrong"}).status_code in (401, 503)


def test_bad_input_is_refused_before_touching_the_database(monkeypatch):
    monkeypatch.setattr(APP, "ATLAS_ADMIN_TOKEN", "t", raising=False)
    h = {"Authorization": "Bearer t", "X-Admin-User": "%E5%BC%A0%E4%B8%89"}
    assert client.post("/api/judgments/country", json={**BODY, "note": ""}, headers=h).status_code == 422
    assert client.post("/api/judgments/country", json={**BODY, "country": "China"}, headers=h).status_code == 422
    assert client.post("/api/judgments/country", json={**BODY, "extra": 1}, headers=h).status_code == 422
    assert client.post("/api/judgments/same-drug", json={"drug_a": "drug:a:b", "drug_b": "drug:a:c", "verdict": "maybe", "note": "n"},
                       headers=h).status_code == 422
    assert client.get("/api/judgments/pending?kind=bogus").status_code == 422
    assert client.get("/api/judgments/impact/trial/x").status_code == 404
