from fastapi.testclient import TestClient

from src.api import create_app

H = {"X-API-Key": "test-key-123"}


def client(tm):
    return TestClient(create_app(tm))


def test_health_is_public(tm):
    with client(tm) as c:
        r = c.get("/health")
    assert r.status_code == 200 and r.json()["db_ok"] is True
    assert r.headers["X-Frame-Options"] == "DENY"


def test_auth_required(tm):
    with client(tm) as c:
        assert c.get("/tickets").status_code == 401
        assert c.get("/tickets", headers={"X-API-Key": "wrong"}).status_code == 401
        assert c.post("/stream/token").status_code == 401


def test_ingest_list_update_flow(tm):
    with client(tm) as c:
        r = c.post("/ingest", json={"log_text": "PACS error: archive unreachable MRN: Z9999999",
                                    "source": "pacs-01"}, headers=H)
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
        assert c.get("/stats", headers=H).json()["realtime"]["ingest_lines"] == 1


def test_ingest_dedups_repeats(tm):
    with client(tm) as c:
        lines = "\n".join(f"2026-12-20 10:00:0{i} Authentication failed for user svc_pacs from 10.0.0.{i}"
                          for i in range(5))
        r = c.post("/ingest", json={"log_text": lines}, headers=H).json()
        assert r["created"] == 1 and r["recurred"] == 4
        t = c.get(f"/tickets/{r['ticket_ids'][0]}", headers=H).json()
        assert t["occurrences"] == 5


def test_bad_source_rejected(tm):
    with client(tm) as c:
        r = c.post("/ingest", json={"log_text": "x", "source": "a b<script>"}, headers=H)
        assert r.status_code == 422


def test_server_without_key_refuses(tm):
    from dataclasses import replace
    tm.s = replace(tm.s, api_key="")
    with client(tm) as c:
        assert c.get("/stats", headers=H).status_code == 503


def test_console_served_with_csp(tm):
    with client(tm) as c:
        r = c.get("/console")
        assert r.status_code == 200 and "Triage Ward" in r.text
        assert "script-src 'self'" in r.headers["Content-Security-Policy"]
        assert c.get("/console/console.js").status_code == 200
        assert c.get("/console/secrets.txt").status_code == 404
        assert c.get("/console/..%2Fapi.py").status_code == 404
