"""Storage layer. Oracle Database is the production backend; SQLite is a
drop-in for local demos and unit tests. Both expose the same interface and
use bind variables exclusively (no string-built SQL from user input).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

from .config import Settings

TICKET_COLUMNS = (
    "id", "incident_type", "severity", "priority", "category", "status", "summary",
    "log_entry", "patient_care_impact", "ai_triage", "assigned_to", "sla_due",
    "created_at", "updated_at", "fingerprint", "occurrences", "last_seen",
)
UPDATABLE = {"status", "assigned_to", "priority", "summary"}
STATUSES = {"OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"}


def _iso(v: Any) -> Any:
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).isoformat()
    return v


class Repository(ABC):
    @abstractmethod
    def init_schema(self) -> None: ...

    @abstractmethod
    def insert_ticket(self, t: dict) -> int: ...

    @abstractmethod
    def get_ticket(self, ticket_id: int) -> dict | None: ...

    @abstractmethod
    def list_tickets(self, status: str | None = None, limit: int = 200) -> list[dict]: ...

    @abstractmethod
    def update_ticket(self, ticket_id: int, fields: dict) -> bool: ...

    @abstractmethod
    def find_open_by_fingerprint(self, fingerprint: str, since: datetime) -> dict | None: ...

    @abstractmethod
    def bump_occurrence(self, ticket_id: int) -> int: ...

    @abstractmethod
    def set_triage(self, ticket_id: int, *, ai_triage: dict, summary: str, severity: str,
                   priority: str, patient_care_impact: bool, sla_due: datetime) -> bool: ...

    @abstractmethod
    def audit(self, actor: str, action: str, ticket_id: int | None, detail: str = "") -> None: ...

    @abstractmethod
    def list_audit(self, limit: int = 100) -> list[dict]: ...

    @abstractmethod
    def ping(self) -> bool: ...

    @staticmethod
    def _row_to_ticket(row: dict) -> dict:
        row = {k.lower(): _iso(v) for k, v in row.items()}
        if hasattr(row.get("ai_triage"), "read"):
            row["ai_triage"] = row["ai_triage"].read()
        if isinstance(row.get("ai_triage"), str) and row["ai_triage"]:
            row["ai_triage"] = json.loads(row["ai_triage"])
        row["patient_care_impact"] = bool(row.get("patient_care_impact"))
        return row

    @staticmethod
    def _check_fields(fields: dict) -> dict:
        bad = set(fields) - UPDATABLE
        if bad:
            raise ValueError(f"Fields not updatable: {sorted(bad)}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"Invalid status {fields['status']!r}")
        return fields


class SQLiteRepository(Repository):
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row

    def init_schema(self) -> None:
        with self._lock, self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tickets (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  incident_type TEXT NOT NULL, severity TEXT NOT NULL,
                  priority TEXT NOT NULL, category TEXT NOT NULL,
                  status TEXT NOT NULL DEFAULT 'OPEN', summary TEXT NOT NULL,
                  log_entry TEXT, patient_care_impact INTEGER NOT NULL DEFAULT 0,
                  ai_triage TEXT, assigned_to TEXT, sla_due TEXT NOT NULL,
                  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                  fingerprint TEXT, occurrences INTEGER NOT NULL DEFAULT 1, last_seen TEXT);
                CREATE TABLE IF NOT EXISTS audit_log (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL,
                  action TEXT NOT NULL, ticket_id INTEGER, detail TEXT,
                  created_at TEXT NOT NULL);
                """
            )
            # Migrate databases created before the real-time columns existed.
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(tickets)")}
            for col, ddl in (("fingerprint", "TEXT"), ("occurrences", "INTEGER NOT NULL DEFAULT 1"),
                             ("last_seen", "TEXT")):
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE tickets ADD COLUMN {col} {ddl}")
            self.conn.execute("CREATE INDEX IF NOT EXISTS ix_tickets_fp ON tickets (fingerprint, status)")

    def insert_ticket(self, t: dict) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self.conn:
            cur = self.conn.execute(
                "INSERT INTO tickets (incident_type, severity, priority, category, status,"
                " summary, log_entry, patient_care_impact, ai_triage, assigned_to, sla_due,"
                " created_at, updated_at, fingerprint, occurrences, last_seen)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)",
                (t["incident_type"], t["severity"], t["priority"], t["category"],
                 t.get("status", "OPEN"), t["summary"], t.get("log_entry"),
                 int(bool(t.get("patient_care_impact"))),
                 json.dumps(t["ai_triage"]) if t.get("ai_triage") else None,
                 t.get("assigned_to"), _iso(t["sla_due"]), now, now, t.get("fingerprint"), now),
            )
            return int(cur.lastrowid)

    def get_ticket(self, ticket_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        return self._row_to_ticket(dict(row)) if row else None

    def list_tickets(self, status: str | None = None, limit: int = 200) -> list[dict]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM tickets WHERE status = ? ORDER BY sla_due LIMIT ?", (status, limit)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM tickets ORDER BY sla_due LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_ticket(dict(r)) for r in rows]

    def update_ticket(self, ticket_id: int, fields: dict) -> bool:
        fields = self._check_fields(fields)
        if not fields:
            return False
        # Column names come from the UPDATABLE allow-list, never from input.
        sets = ", ".join(f"{k} = ?" for k in fields)  # nosec B608
        params = [*fields.values(), datetime.now(timezone.utc).isoformat(), ticket_id]
        with self._lock, self.conn:
            cur = self.conn.execute(
                f"UPDATE tickets SET {sets}, updated_at = ? WHERE id = ?", params  # noqa: S608  # nosec B608
            )
            return cur.rowcount == 1

    def find_open_by_fingerprint(self, fingerprint: str, since: datetime) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM tickets WHERE fingerprint = ? AND status IN ('OPEN','IN_PROGRESS')"
            " AND last_seen >= ? ORDER BY id DESC LIMIT 1", (fingerprint, _iso(since)),
        ).fetchone()
        return self._row_to_ticket(dict(row)) if row else None

    def bump_occurrence(self, ticket_id: int) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE tickets SET occurrences = occurrences + 1, last_seen = ?, updated_at = ?"
                " WHERE id = ?", (now, now, ticket_id))
            return int(self.conn.execute(
                "SELECT occurrences FROM tickets WHERE id = ?", (ticket_id,)).fetchone()[0])

    def set_triage(self, ticket_id: int, *, ai_triage: dict, summary: str, severity: str,
                   priority: str, patient_care_impact: bool, sla_due: datetime) -> bool:
        with self._lock, self.conn:
            cur = self.conn.execute(
                "UPDATE tickets SET ai_triage = ?, summary = ?, severity = ?, priority = ?,"
                " patient_care_impact = ?, sla_due = ?, updated_at = ? WHERE id = ?",
                (json.dumps(ai_triage), summary[:500], severity, priority, int(patient_care_impact),
                 _iso(sla_due), datetime.now(timezone.utc).isoformat(), ticket_id))
            return cur.rowcount == 1

    def audit(self, actor: str, action: str, ticket_id: int | None, detail: str = "") -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO audit_log (actor, action, ticket_id, detail, created_at)"
                " VALUES (?,?,?,?,?)",
                (actor, action, ticket_id, detail[:1000], datetime.now(timezone.utc).isoformat()),
            )

    def list_audit(self, limit: int = 100) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def ping(self) -> bool:
        return self.conn.execute("SELECT 1").fetchone()[0] == 1


class OracleRepository(Repository):
    """Oracle Database (19c / 23ai) via python-oracledb thin mode (no Instant Client)."""

    def __init__(self, s: Settings):
        import oracledb  # imported lazily so SQLite users don't need it

        self._oracledb = oracledb
        self.pool = oracledb.create_pool(
            user=s.oracle_user, password=s.oracle_password, dsn=s.oracle_dsn,
            min=s.pool_min, max=s.pool_max, increment=1,
        )

    def _exec(self, sql: str, params: Any = None, *, fetch: str | None = None, out=None):
        with self.pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(sql, params or {})
            result = None
            if fetch:
                cols = [d[0] for d in cur.description]
                rows = cur.fetchall() if fetch == "all" else [cur.fetchone()]
                result = [dict(zip(cols, r, strict=True)) for r in rows if r is not None]
            else:
                result = cur.rowcount
            conn.commit()
            return result

    def init_schema(self) -> None:
        ddl = [
            """CREATE TABLE tickets (
                 id NUMBER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                 incident_type VARCHAR2(64) NOT NULL,
                 severity VARCHAR2(16) NOT NULL
                   CHECK (severity IN ('CRITICAL','HIGH','MEDIUM','LOW')),
                 priority VARCHAR2(4) NOT NULL CHECK (priority IN ('P1','P2','P3','P4')),
                 category VARCHAR2(64) NOT NULL,
                 status VARCHAR2(16) DEFAULT 'OPEN' NOT NULL
                   CHECK (status IN ('OPEN','IN_PROGRESS','RESOLVED','CLOSED')),
                 summary VARCHAR2(500) NOT NULL, log_entry VARCHAR2(4000),
                 patient_care_impact NUMBER(1) DEFAULT 0 NOT NULL,
                 ai_triage CLOB CHECK (ai_triage IS JSON), assigned_to VARCHAR2(128),
                 sla_due TIMESTAMP WITH TIME ZONE NOT NULL,
                 created_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
                 updated_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL)""",
            "CREATE INDEX ix_tickets_status_sla ON tickets (status, sla_due)",
            # Real-time columns (ALTER is a no-op error on re-run: ORA-01430).
            "ALTER TABLE tickets ADD (fingerprint VARCHAR2(64), occurrences NUMBER DEFAULT 1 NOT NULL,"
            " last_seen TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP)",
            "CREATE INDEX ix_tickets_fp ON tickets (fingerprint, status)",
            """CREATE TABLE audit_log (
                 id NUMBER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                 actor VARCHAR2(128) NOT NULL, action VARCHAR2(64) NOT NULL,
                 ticket_id NUMBER, detail VARCHAR2(1000),
                 created_at TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL)""",
        ]
        for stmt in ddl:
            try:
                self._exec(stmt)
            except self._oracledb.DatabaseError as e:
                # ORA-00955 / ORA-01408: object already exists -> idempotent
                if e.args[0].code not in (955, 1408, 1430):
                    raise

    def insert_ticket(self, t: dict) -> int:
        with self.pool.acquire() as conn, conn.cursor() as cur:
            out_id = cur.var(int)
            cur.execute(
                """INSERT INTO tickets (incident_type, severity, priority, category, status,
                     summary, log_entry, patient_care_impact, ai_triage, assigned_to, sla_due,
                    fingerprint)
                   VALUES (:it, :sev, :pri, :cat, :st, :sm, :le, :pci, :ai, :asg, :due, :fp)
                   RETURNING id INTO :out_id""",
                it=t["incident_type"], sev=t["severity"], pri=t["priority"], cat=t["category"],
                st=t.get("status", "OPEN"), sm=t["summary"][:500],
                le=(t.get("log_entry") or "")[:4000],
                pci=int(bool(t.get("patient_care_impact"))),
                ai=json.dumps(t["ai_triage"]) if t.get("ai_triage") else None,
                asg=t.get("assigned_to"), due=t["sla_due"], fp=t.get("fingerprint"), out_id=out_id,
            )
            conn.commit()
            return int(out_id.getvalue()[0])

    def get_ticket(self, ticket_id: int) -> dict | None:
        rows = self._exec("SELECT * FROM tickets WHERE id = :id", {"id": ticket_id}, fetch="one")
        return self._row_to_ticket(rows[0]) if rows else None

    def list_tickets(self, status: str | None = None, limit: int = 200) -> list[dict]:
        if status:
            sql = ("SELECT * FROM tickets WHERE status = :st ORDER BY sla_due "
                   "FETCH FIRST :lim ROWS ONLY")
            rows = self._exec(sql, {"st": status, "lim": limit}, fetch="all")
        else:
            sql = "SELECT * FROM tickets ORDER BY sla_due FETCH FIRST :lim ROWS ONLY"
            rows = self._exec(sql, {"lim": limit}, fetch="all")
        return [self._row_to_ticket(r) for r in rows]

    def update_ticket(self, ticket_id: int, fields: dict) -> bool:
        fields = self._check_fields(fields)
        if not fields:
            return False
        sets = ", ".join(f"{k} = :{k}" for k in fields)  # allow-listed names  # nosec B608
        sql = f"UPDATE tickets SET {sets}, updated_at = SYSTIMESTAMP WHERE id = :id"  # noqa: S608  # nosec B608
        return self._exec(sql, {**fields, "id": ticket_id}) == 1

    def find_open_by_fingerprint(self, fingerprint: str, since: datetime) -> dict | None:
        rows = self._exec(
            "SELECT * FROM tickets WHERE fingerprint = :fp AND status IN ('OPEN','IN_PROGRESS')"
            " AND last_seen >= :since ORDER BY id DESC FETCH FIRST 1 ROWS ONLY",
            {"fp": fingerprint, "since": since}, fetch="one")
        return self._row_to_ticket(rows[0]) if rows else None

    def bump_occurrence(self, ticket_id: int) -> int:
        with self.pool.acquire() as conn, conn.cursor() as cur:
            out = cur.var(int)
            cur.execute(
                "UPDATE tickets SET occurrences = occurrences + 1, last_seen = SYSTIMESTAMP,"
                " updated_at = SYSTIMESTAMP WHERE id = :id RETURNING occurrences INTO :o",
                id=ticket_id, o=out)
            conn.commit()
            return int(out.getvalue()[0])

    def set_triage(self, ticket_id: int, *, ai_triage: dict, summary: str, severity: str,
                   priority: str, patient_care_impact: bool, sla_due: datetime) -> bool:
        return self._exec(
            "UPDATE tickets SET ai_triage = :ai, summary = :sm, severity = :sev, priority = :pri,"
            " patient_care_impact = :pci, sla_due = :due, updated_at = SYSTIMESTAMP WHERE id = :id",
            {"ai": json.dumps(ai_triage), "sm": summary[:500], "sev": severity, "pri": priority,
             "pci": int(patient_care_impact), "due": sla_due, "id": ticket_id}) == 1

    def audit(self, actor: str, action: str, ticket_id: int | None, detail: str = "") -> None:
        self._exec(
            "INSERT INTO audit_log (actor, action, ticket_id, detail) VALUES (:a,:ac,:t,:d)",
            {"a": actor, "ac": action, "t": ticket_id, "d": detail[:1000]},
        )

    def list_audit(self, limit: int = 100) -> list[dict]:
        rows = self._exec(
            "SELECT * FROM audit_log ORDER BY id DESC FETCH FIRST :lim ROWS ONLY",
            {"lim": limit}, fetch="all",
        )
        return [{k.lower(): _iso(v) for k, v in r.items()} for r in rows]

    def ping(self) -> bool:
        return self._exec("SELECT 1 FROM dual", fetch="one")[0]["1"] == 1


def get_repository(s: Settings) -> Repository:
    if s.db_backend == "oracle":
        if not s.oracle_password:
            raise RuntimeError("HCIT_ORACLE_PASSWORD must be set for the Oracle backend")
        repo: Repository = OracleRepository(s)
    elif s.db_backend == "sqlite":
        repo = SQLiteRepository(s.sqlite_path)
    else:
        raise ValueError(f"Unknown db backend {s.db_backend!r}")
    repo.init_schema()
    return repo
