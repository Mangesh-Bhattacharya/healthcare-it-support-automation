"""Runs only when HCIT_ORACLE_PASSWORD is set (CI service container / local Oracle Free)."""
import os
import uuid

import pytest

from src.config import load_settings

pytestmark = pytest.mark.skipif(not os.environ.get("HCIT_ORACLE_PASSWORD"),
                                reason="no Oracle database configured")


def test_oracle_roundtrip():
    from dataclasses import replace

    from src.db import get_repository
    from src.llm_triage import LLMTriageEngine
    from src.ticket_manager import TicketManager
    from tests.conftest import fake_ollama

    s = replace(load_settings(), db_backend="oracle")
    repo = get_repository(s)
    repo.init_schema()  # idempotent on second call
    assert repo.ping()
    tm = TicketManager(repo, s, LLMTriageEngine(s, client=fake_ollama(None)))
    marker = uuid.uuid4().hex[:8]
    ids = tm.ingest_logs(f"ORA-12514 listener {marker} MRN: A7654321")["created"]
    t = repo.get_ticket(ids[0])
    assert t["priority"] == "P1" and marker in t["log_entry"] and "A7654321" not in t["log_entry"]
    assert t["ai_triage"]["severity"] == "CRITICAL"
    assert tm.update(ids[0], {"status": "CLOSED"}, "it")
    assert repo.get_ticket(ids[0])["status"] == "CLOSED"
    assert any(a["ticket_id"] == ids[0] for a in repo.list_audit())
    # dedup: the same incident again bumps a fresh open ticket instead of creating one
    ids2 = tm.ingest_logs(f"ORA-12514 listener {marker}x MRN: A7654321")
    assert len(ids2["created"]) == 1
    again = tm.ingest_logs(f"2026-12-20 10:00:01 ORA-12514 listener {marker}x MRN: B1111111")
    assert again["recurred"] == ids2["created"]
    assert repo.get_ticket(ids2["created"][0])["occurrences"] == 2
