"""Ticket lifecycle: incidents -> AI-triaged, SLA-tracked tickets in Oracle."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .config import Settings, load_settings
from .db import Repository, get_repository
from .llm_triage import LLMTriageEngine
from .log_analyzer import LogAnalyzer
from .phi import redact

PRIORITY = {"CRITICAL": "P1", "HIGH": "P2", "MEDIUM": "P3", "LOW": "P4"}


class TicketManager:
    def __init__(self, repo: Repository, settings: Settings, triage: LLMTriageEngine | None = None):
        self.repo = repo
        self.s = settings
        self.triage = triage or LLMTriageEngine(settings)

    def create_from_incident(self, incident: dict, actor: str = "system") -> int:
        safe = {**incident, "log_entry": redact(incident.get("log_entry", ""))}
        t = self.triage.triage(safe)
        severity = t.severity
        due = datetime.now(timezone.utc) + timedelta(minutes=int(self.s.sla_minutes[severity]))
        ticket_id = self.repo.insert_ticket({
            "incident_type": safe.get("type", "unknown"),
            "severity": severity,
            "priority": PRIORITY[severity],
            "category": safe.get("category", "General"),
            "summary": t.summary,
            "log_entry": safe["log_entry"],
            "patient_care_impact": t.affects_patient_care,
            "ai_triage": t.model_dump(),
            "sla_due": due,
        })
        self.repo.audit(actor, "CREATE", ticket_id, f"{severity} via {t.source}")
        return ticket_id

    def ingest_logs(self, log_text: str, actor: str = "system") -> list[int]:
        incidents = LogAnalyzer().parse_logs(log_text)
        return [self.create_from_incident(i, actor) for i in incidents if "error" not in i]

    def update(self, ticket_id: int, fields: dict, actor: str) -> bool:
        ok = self.repo.update_ticket(ticket_id, fields)
        if ok:
            self.repo.audit(actor, "UPDATE", ticket_id, ", ".join(f"{k}={v}" for k, v in fields.items()))
        return ok

    def sla_breaches(self, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(timezone.utc)
        out = []
        for t in self.repo.list_tickets():
            if t["status"] in ("RESOLVED", "CLOSED"):
                continue
            if datetime.fromisoformat(t["sla_due"]) < now:
                out.append(t)
        return out

    def stats(self) -> dict:
        tickets = self.repo.list_tickets(limit=10000)
        by_sev: dict[str, int] = {}
        by_status: dict[str, int] = {}
        for t in tickets:
            by_sev[t["severity"]] = by_sev.get(t["severity"], 0) + 1
            by_status[t["status"]] = by_status.get(t["status"], 0) + 1
        return {
            "total": len(tickets),
            "by_severity": by_sev,
            "by_status": by_status,
            "patient_care_open": sum(
                1 for t in tickets if t["patient_care_impact"] and t["status"] in ("OPEN", "IN_PROGRESS")
            ),
            "sla_breaches": len(self.sla_breaches()),
        }


def build_default() -> TicketManager:
    s = load_settings()
    return TicketManager(get_repository(s), s)


if __name__ == "__main__":
    from pathlib import Path

    tm = build_default()
    sample = Path(__file__).resolve().parent.parent / "logs" / "sample_logs" / "application.log"
    ids = tm.ingest_logs(sample.read_text(encoding="utf-8"))
    print(f"Database initialised ({tm.s.db_backend}); created {len(ids)} tickets from sample log.")
    print(tm.stats())
