from fastapi.testclient import TestClient

from src.api import create_app

H = {"X-API-Key": "test-key-123"}


def client(tm):
    return TestClient(create_app(tm))


def test_health_is_public(tm):
    r = client(tm).get("/health")
    assert r.status_code == 200 and r.json()["db_ok"] is True
    assert r.headers["X-Frame-Options"] == "DENY"


def test_auth_required(tm):
    c = client(tm)
    assert c.get("/tickets").status_code == 401
    assert c.get("/tickets", headers={"X-API-Key": "wrong"}).status_code == 401


def test_ingest_list_update_flow(tm):
    c = client(tm)
    r = c.post("/ingest", json={"log_text": "PACS error: archive unreachable MRN: Z9999999"},
               headers=H)
    assert r.status_code == 201 and r.json()["created"] == 1
    tid = r.json()["ticket_ids"][0]
    t = c.get(f"/tickets/{tid}", headers=H).json()
    assert "Z9999999" not in t["log_entry"]
    r = c.patch(f"/tickets/{tid}", json={"status": "RESOLVED"}, headers=H)
    assert r.json()["status"] == "RESOLVED"
    assert c.patch(f"/tickets/{tid}", json={"status": "HACKED"}, headers=H).status_code == 422
    assert c.get("/tickets/99999", headers=H).status_code == 404
    audit = c.get("/audit", headers=H).json()
    assert audit[0]["actor"].startswith("key:") and "test-key" not in audit[0]["actor"]


def test_server_without_key_refuses(tm):
    from dataclasses import replace
    tm.s = replace(tm.s, api_key="")
    assert client(tm).get("/stats", headers=H).status_code == 503
