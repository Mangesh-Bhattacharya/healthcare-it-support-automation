"""REST API for the HCIT support platform.

Run:  uvicorn --factory src.api:create_app --host 0.0.0.0 --port 8000
Auth: every endpoint except /health requires the ``X-API-Key`` header.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field

from .config import load_settings
from .db import get_repository
from .llm_triage import LLMTriageEngine
from .ticket_manager import TicketManager

MAX_INGEST_BYTES = 512_000


class IngestRequest(BaseModel):
    log_text: str = Field(min_length=1, max_length=MAX_INGEST_BYTES)


class TicketUpdate(BaseModel):
    status: Literal["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"] | None = None
    assigned_to: str | None = Field(default=None, max_length=128)


def create_app(tm: TicketManager | None = None) -> FastAPI:
    settings = load_settings() if tm is None else tm.s
    if tm is None:
        tm = TicketManager(get_repository(settings), settings, LLMTriageEngine(settings))

    app = FastAPI(
        title="HCIT Support Automation API",
        version="2.0.0",
        docs_url="/docs",
        redoc_url=None,
    )
    app.state.tm = tm
    key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

    def require_key(key: str | None = Security(key_header)) -> str:
        expected = tm.s.api_key
        if not expected:
            raise HTTPException(503, "API key not configured on server")
        if not key or not secrets.compare_digest(key.encode(), expected.encode()):
            raise HTTPException(401, "Invalid or missing API key")
        # Actor id for the audit trail: a fingerprint, never the key itself.
        return "key:" + hashlib.sha256(key.encode()).hexdigest()[:12]

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/health")
    def health():
        db_ok = False
        try:
            db_ok = tm.repo.ping()
        except Exception:  # noqa: BLE001 - health must never raise
            db_ok = False
        return {"status": "ok" if db_ok else "degraded", "database": tm.s.db_backend,
                "db_ok": db_ok, "llm_model": tm.s.llm_model, "llm_ok": tm.triage.available()}

    @app.post("/ingest", status_code=201)
    def ingest(req: IngestRequest, actor: str = Depends(require_key)):
        ids = tm.ingest_logs(req.log_text, actor)
        return {"created": len(ids), "ticket_ids": ids}

    @app.get("/tickets")
    def list_tickets(status: str | None = None, limit: int = 200, _: str = Depends(require_key)):
        return tm.repo.list_tickets(status=status, limit=max(1, min(limit, 1000)))

    @app.get("/tickets/{ticket_id}")
    def get_ticket(ticket_id: int, _: str = Depends(require_key)):
        t = tm.repo.get_ticket(ticket_id)
        if not t:
            raise HTTPException(404, "Ticket not found")
        return t

    @app.patch("/tickets/{ticket_id}")
    def update_ticket(ticket_id: int, body: TicketUpdate, actor: str = Depends(require_key)):
        fields = body.model_dump(exclude_none=True)
        if not fields:
            raise HTTPException(400, "No fields to update")
        if not tm.update(ticket_id, fields, actor):
            raise HTTPException(404, "Ticket not found")
        return tm.repo.get_ticket(ticket_id)

    @app.get("/stats")
    def stats(_: str = Depends(require_key)):
        return tm.stats()

    @app.get("/audit")
    def audit(limit: int = 100, _: str = Depends(require_key)):
        return tm.repo.list_audit(limit=max(1, min(limit, 1000)))

    return app
