"""Ticket lifecycle: incidents -> deduplicated, SLA-tracked tickets in Oracle.

Real-time flow
--------------
1. ``process_incident`` runs on the ingest path and takes milliseconds: redact,
   fingerprint, then either bump an open duplicate or create a ticket with the
   deterministic rule triage. A ``ticket.created`` event goes out immediately.
2. ``enrich`` runs later on a background worker: the local LLM adds summary,
   cause and steps, may escalate severity (never lower it), and a
   ``ticket.enriched`` event goes out.
So a P1 is on screen before the model has even been asked.
"""

from __future__ import annotations

import hashlib
import re
import threading
from datetime import datetime, timedelta, timezone

from .config import Settings, load_settings
from .db import Repository, get_repository
from .events import EventBus
from .llm_triage import SEVERITY_RANK, LLMTriageEngine, rule_based_triage
from .log_analyzer import LogAnalyzer
from .phi import redact

PRIORITY = {"CRITICAL": "P1", "HIGH": "P2", "MEDIUM": "P3", "LOW": "P4"}

_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}"
)
_VOLATILE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b|\b0x[0-9a-f]+\b|\b\d+\b", re.I)


def fingerprint(incident: dict) -> str:
    """Stable key for 'the same problem again': timestamps, IPs, counters and hex removed."""
    msg = _TIMESTAMP.sub("", incident.get("log_entry") or "")  # with or without a timestamp = same
    msg = _VOLATILE.sub("#", msg.lower())
    msg = re.sub(r"\s+", " ", msg).strip()
    raw = f"{incident.get('type')}|{incident.get('category')}|{msg}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


class TicketManager:
    def __init__(self, repo: Repository, settings: Settings, triage: LLMTriageEngine | None = None,
                 bus: EventBus | None = None, dedup_window_minutes: int = 10):
        self.repo = repo
        self.s = settings
        self.triage = triage or LLMTriageEngine(settings)
        self.bus = bus or EventBus()
        self.dedup_window = timedelta(minutes=dedup_window_minutes)
        self._dedup_lock = threading.Lock()  # find-then-insert must be atomic per process

    def _due(self, severity: str, start: datetime | None = None) -> datetime:
        start = start or datetime.now(timezone.utc)
        return start + timedelta(minutes=int(self.s.sla_minutes[severity]))

    # ---------- fast path (ingest) ----------
    def process_incident(self, incident: dict, actor: str = "system") -> tuple[int, bool]:
        """Returns (ticket_id, created). created=False means an open duplicate was bumped."""
        safe = {**incident, "log_entry": redact(incident.get("log_entry", ""))}
        with self._dedup_lock:
            return self._process_locked(safe, actor)

    def _process_locked(self, safe: dict, actor: str) -> tuple[int, bool]:
        fp = fingerprint(safe)
        existing = self.repo.find_open_by_fingerprint(fp, datetime.now(timezone.utc) - self.dedup_window)
        if existing:
            n = self.repo.bump_occurrence(existing["id"])
            self.bus.publish("ticket.recurred", {"id": existing["id"], "occurrences": n})
            return existing["id"], False

        base = rule_based_triage(safe)
        triage = {**base.model_dump(), "llm_status": "pending" if self.s.llm_enabled else "disabled"}
        ticket_id = self.repo.insert_ticket({
            "incident_type": safe.get("type", "unknown"),
            "severity": base.severity,
            "priority": PRIORITY[base.severity],
            "category": safe.get("category", "General"),
            "summary": base.summary,
            "log_entry": safe["log_entry"],
            "patient_care_impact": base.affects_patient_care,
            "ai_triage": triage,
            "sla_due": self._due(base.severity),
            "fingerprint": fp,
        })
        self.repo.audit(actor, "CREATE", ticket_id, f"{base.severity} via rules")
        self.bus.publish("ticket.created", self.repo.get_ticket(ticket_id))
        return ticket_id, True

    # ---------- slow path (background) ----------
    def enrich(self, ticket_id: int) -> dict | None:
        t = self.repo.get_ticket(ticket_id)
        if not t or t["status"] in ("RESOLVED", "CLOSED"):
            return None
        incident = {"type": t["incident_type"], "category": t["category"],
                    "severity": t["severity"], "log_entry": t["log_entry"],
                    "patient_care_impact": t["patient_care_impact"]}
        result = self.triage.triage(incident)
        severity = t["severity"]
        if SEVERITY_RANK[result.severity] > SEVERITY_RANK[severity]:
            severity = result.severity  # escalation only
        created = datetime.fromisoformat(t["created_at"])
        due = min(datetime.fromisoformat(t["sla_due"]), self._due(severity, created))
        triage = {**result.model_dump(), "severity": severity,
                  "llm_status": "done" if result.source == "llm" else "unavailable"}
        self.repo.set_triage(ticket_id, ai_triage=triage,
                             summary=result.summary if result.source == "llm" else t["summary"],
                             severity=severity, priority=PRIORITY[severity],
                             patient_care_impact=result.affects_patient_care or t["patient_care_impact"],
                             sla_due=due)
        if severity != t["severity"]:
            self.repo.audit("llm", "ESCALATE", ticket_id, f"{t['severity']} -> {severity}")
        updated = self.repo.get_ticket(ticket_id)
        self.bus.publish("ticket.enriched", updated)
        return updated

    # ---------- convenience / batch ----------
    def create_from_incident(self, incident: dict, actor: str = "system") -> int:
        ticket_id, created = self.process_incident(incident, actor)
        if created:
            self.enrich(ticket_id)
        return ticket_id

    def ingest_logs(self, log_text: str, actor: str = "system", *, enrich_inline: bool = True,
                    on_created=None) -> dict:
        """Parse text, create or bump tickets. Returns {'created': [...], 'recurred': [...]}."""
        created, recurred = [], []
        for inc in LogAnalyzer().parse_logs(log_text):
            if "error" in inc:
                continue
            tid, is_new = self.process_incident(inc, actor)
            if is_new:
                created.append(tid)
                if enrich_inline:
                    self.enrich(tid)
                elif on_created:
                    on_created(tid)
            else:
                recurred.append(tid)
        return {"created": created, "recurred": recurred}

    def update(self, ticket_id: int, fields: dict, actor: str) -> bool:
        ok = self.repo.update_ticket(ticket_id, fields)
        if ok:
            self.repo.audit(actor, "UPDATE", ticket_id, ", ".join(f"{k}={v}" for k, v in fields.items()))
            self.bus.publish("ticket.updated", self.repo.get_ticket(ticket_id))
        return ok

    def sla_breaches(self, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(timezone.utc)
        return [t for t in self.repo.list_tickets(limit=10000)
                if t["status"] not in ("RESOLVED", "CLOSED")
                and datetime.fromisoformat(t["sla_due"]) < now]

    def stats(self) -> dict:
        tickets = self.repo.list_tickets(limit=10000)
        now = datetime.now(timezone.utc)
        by_sev: dict[str, int] = {}
        by_status: dict[str, int] = {}
        for t in tickets:
            by_sev[t["severity"]] = by_sev.get(t["severity"], 0) + 1
            by_status[t["status"]] = by_status.get(t["status"], 0) + 1
        active = [t for t in tickets if t["status"] in ("OPEN", "IN_PROGRESS")]
        return {
            "total": len(tickets),
            "by_severity": by_sev,
            "by_status": by_status,
            "open": len(active),
            "p1_open": sum(1 for t in active if t["priority"] == "P1"),
            "patient_care_open": sum(1 for t in active if t["patient_care_impact"]),
            "sla_breaches": sum(1 for t in active if datetime.fromisoformat(t["sla_due"]) < now),
        }


def build_default() -> TicketManager:
    s = load_settings()
    return TicketManager(get_repository(s), s)


if __name__ == "__main__":
    from pathlib import Path

    tm = build_default()
    sample = Path(__file__).resolve().parent.parent / "logs" / "sample_logs" / "application.log"
    res = tm.ingest_logs(sample.read_text(encoding="utf-8"))
    print(f"Database initialised ({tm.s.db_backend}); created {len(res['created'])} tickets from sample log.")
    print(tm.stats())
