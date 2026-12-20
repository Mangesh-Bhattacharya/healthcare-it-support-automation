from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

LOGS = Path(__file__).resolve().parent.parent / "logs" / "sample_logs"


def test_ingest_creates_redacted_prioritized_tickets(tm):
    ids = tm.ingest_logs((LOGS / "application.log").read_text())["created"]
    assert len(ids) >= 4
    tickets = tm.repo.list_tickets()
    assert all("A1234567" not in (t["log_entry"] or "") for t in tickets)
    assert {t["priority"] for t in tickets} <= {"P1", "P2", "P3", "P4"}
    crit = [t for t in tickets if t["severity"] == "CRITICAL"]
    assert crit and all(t["priority"] == "P1" for t in crit)
    assert tickets[0]["ai_triage"]["source"] == "rules"
    assert tickets[0]["ai_triage"]["llm_status"] == "unavailable"  # fake LLM is down


def test_update_and_audit(tm):
    tid = tm.ingest_logs("ORA-01034 ORACLE not available")["created"][0]
    assert tm.update(tid, {"status": "IN_PROGRESS", "assigned_to": "mangesh"}, "tester")
    assert tm.repo.get_ticket(tid)["status"] == "IN_PROGRESS"
    actions = [a["action"] for a in tm.repo.list_audit()]
    assert actions[:2] == ["UPDATE", "CREATE"]


def test_update_rejects_unknown_fields_and_status(tm):
    tid = tm.ingest_logs("ORA-01034 ORACLE not available")["created"][0]
    with pytest.raises(ValueError):
        tm.update(tid, {"severity": "LOW"}, "x")
    with pytest.raises(ValueError):
        tm.update(tid, {"status": "DELETED"}, "x")


def test_sla_breach(tm):
    tm.ingest_logs("ORA-01034 ORACLE not available")
    later = datetime.now(timezone.utc) + timedelta(minutes=16)
    assert len(tm.sla_breaches(now=later)) == 1
    assert tm.sla_breaches() == []
    s = tm.stats()
    assert s["total"] == 1 and s["patient_care_open"] == 1
