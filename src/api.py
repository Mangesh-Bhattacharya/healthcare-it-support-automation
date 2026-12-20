"""REST + live-stream API for the HCIT support platform.

Run:  uvicorn --factory src.api:create_app --host 0.0.0.0 --port 8000
Auth: every endpoint except /health and the console's static files requires
the ``X-API-Key`` header. The live stream uses a 60-second token from
POST /stream/token (EventSource cannot send headers).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Security
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field

from . import stream_auth
from .config import load_settings
from .db import get_repository
from .llm_triage import LLMTriageEngine
from .realtime import RealtimeEngine
from .ticket_manager import TicketManager

MAX_INGEST_BYTES = 512_000
STATIC = Path(__file__).resolve().parent / "static"
# Fixed allow-list: request input selects a key, never builds a path.
CONSOLE_ASSETS = {
    "console.js": (STATIC / "console.js", "text/javascript"),
    "console.css": (STATIC / "console.css", "text/css"),
}
STREAM_MAX_SECONDS = 3600     # force re-auth at least hourly
HEARTBEAT_SECONDS = 15
CONSOLE_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
               "img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


class IngestRequest(BaseModel):
    log_text: str = Field(min_length=1, max_length=MAX_INGEST_BYTES)
    source: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")


class TicketUpdate(BaseModel):
    status: Literal["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"] | None = None
    assigned_to: str | None = Field(default=None, max_length=128)


def create_app(tm: TicketManager | None = None, *, sla_interval: float = 5.0) -> FastAPI:
    settings = load_settings() if tm is None else tm.s
    if tm is None:
        tm = TicketManager(get_repository(settings), settings, LLMTriageEngine(settings))
    engine = RealtimeEngine(tm, sla_interval=sla_interval)
    stream_secret = stream_auth.new_secret()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await engine.start()
        yield
        await engine.stop()

    app = FastAPI(title="HCIT Support Automation API", version="3.0.0",
                  docs_url="/docs", redoc_url=None, lifespan=lifespan)
    app.state.tm = tm
    app.state.engine = engine
    key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

    def require_key(key: str | None = Security(key_header)) -> str:
        expected = tm.s.api_key
        if not expected:
            raise HTTPException(503, "API key not configured on server")
        if not key or not secrets.compare_digest(key.encode(), expected.encode()):
            raise HTTPException(401, "Invalid or missing API key")
        return "key:" + hashlib.sha256(key.encode()).hexdigest()[:12]

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers.setdefault("Cache-Control", "no-store")
        if request.url.path.startswith("/console"):
            resp.headers["Content-Security-Policy"] = CONSOLE_CSP
        return resp

    @app.get("/health")
    def health():
        try:
            db_ok = tm.repo.ping()
        except Exception:  # noqa: BLE001 - health must never raise
            db_ok = False
        return {"status": "ok" if db_ok else "degraded", "database": tm.s.db_backend,
                "db_ok": db_ok, "llm_model": tm.s.llm_model, "llm_ok": tm.triage.available(),
                "realtime": {"subscribers": tm.bus.subscriber_count,
                             "llm_queue_depth": engine.queue.qsize() if engine.queue else 0}}

    @app.post("/ingest", status_code=201)
    def ingest(req: IngestRequest, actor: str = Depends(require_key)):
        t0 = time.perf_counter()
        who = f"{actor}/{req.source}" if req.source else actor
        res = tm.ingest_logs(req.log_text, who, enrich_inline=False,
                             on_created=engine.submit_enrichment)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        engine.metrics["ingest_lines"] += req.log_text.count("\n") + 1
        engine.metrics["last_ingest_ms"] = ms
        return {"created": len(res["created"]), "ticket_ids": res["created"],
                "recurred": len(res["recurred"]), "recurred_ids": res["recurred"],
                "processing_ms": ms}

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
        return {**tm.stats(), "realtime": engine.snapshot()}

    @app.get("/audit")
    def audit(limit: int = 100, _: str = Depends(require_key)):
        return tm.repo.list_audit(limit=max(1, min(limit, 1000)))

    # ---------------- live stream ----------------
    @app.post("/stream/token")
    def stream_token(actor: str = Depends(require_key)):
        return {"token": stream_auth.issue(stream_secret, actor), "expires_in": stream_auth.TTL_SECONDS}

    @app.get("/events")
    async def events(request: Request, token: str = Query(..., max_length=512),
                     last_event_id: str | None = Header(default=None, alias="Last-Event-ID")):
        if not tm.s.api_key or not stream_auth.verify(stream_secret, token):
            raise HTTPException(401, "Invalid or expired stream token")
        last = int(last_event_id) if last_event_id and last_event_id.isdigit() else None
        queue = tm.bus.subscribe(last)

        async def gen():
            started = time.monotonic()
            try:
                yield "retry: 3000\n\n"
                yield f"event: ready\ndata: {json.dumps({'subscribers': tm.bus.subscriber_count})}\n\n"
                while time.monotonic() - started < STREAM_MAX_SECONDS:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
                    except TimeoutError:
                        yield ": heartbeat\n\n"
                        continue
                    yield (f"id: {ev['id']}\nevent: {ev['type']}\n"
                           f"data: {json.dumps({'ts': ev['ts'], 'data': ev['data']}, default=str)}\n\n")
            finally:
                tm.bus.unsubscribe(queue)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    # ---------------- live console (static) ----------------
    @app.get("/console", include_in_schema=False)
    def console():
        return FileResponse(STATIC / "console.html", media_type="text/html")

    @app.get("/console/{asset}", include_in_schema=False)
    def console_asset(asset: str):
        if asset not in CONSOLE_ASSETS:
            raise HTTPException(404, "Not found")
        path, media = CONSOLE_ASSETS[asset]
        return FileResponse(path, media_type=media)

    return app
