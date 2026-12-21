import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from src import stream_auth
from src.db import SQLiteRepository
from src.events import EventBus
from src.llm_triage import LLMTriageEngine
from src.realtime import RealtimeEngine
from src.ticket_manager import TicketManager, fingerprint
from tests.conftest import fake_ollama

INC = {"type": "service_crash", "severity": "CRITICAL", "category": "Service",
       "patient_care_impact": True, "log_entry": "Service MedImagingSvc terminated unexpectedly"}


def make_tm(settings, reply=None):
    repo = SQLiteRepository(":memory:")
    repo.init_schema()
    return TicketManager(repo, settings, LLMTriageEngine(settings, client=fake_ollama(reply)))


# ---------- fingerprint / dedup ----------
def test_fingerprint_ignores_volatile_parts():
    a = {**INC, "log_entry": "2026-12-20 10:00:00 Connection refused 10.0.0.1:104 pid 4411"}
    b = {**INC, "log_entry": "2026-12-20 11:12:13 Connection refused 10.9.9.9:104 pid 9"}
    c = {**INC, "log_entry": "2026-12-20 11:12:13 Disk full on /data"}
    d = {**INC, "log_entry": "Connection refused 10.0.0.7:104 pid 1"}  # e.g. syslog without timestamp
    assert fingerprint(a) == fingerprint(b) == fingerprint(d) != fingerprint(c)


def test_dedup_only_while_open_and_within_window(settings):
    tm = make_tm(settings)
    first, new1 = tm.process_incident(INC)
    again, new2 = tm.process_incident(INC)
    assert new1 and not new2 and again == first
    assert tm.repo.get_ticket(first)["occurrences"] == 2
    tm.update(first, {"status": "RESOLVED"}, "it")
    third, new3 = tm.process_incident(INC)  # resolved -> a recurrence is a new ticket
    assert new3 and third != first
    tm.dedup_window = timedelta(seconds=-1)  # window elapsed
    fourth, new4 = tm.process_incident(INC)
    assert new4 and fourth != third


# ---------- fast path vs enrichment ----------
def test_fast_path_creates_rule_ticket_then_llm_escalates(settings):
    reply = {"severity": "CRITICAL", "summary": "Imaging service crash blocks PACS archive",
             "probable_cause": "Access violation", "recommended_steps": ["Restart service"],
             "affects_patient_care": True}
    tm = make_tm(settings, reply)
    medium = {"type": "authentication_failure", "severity": "MEDIUM", "category": "Security",
              "patient_care_impact": False, "log_entry": "Access denied for svc_pacs"}
    tid, _ = tm.process_incident(medium)
    t = tm.repo.get_ticket(tid)
    assert t["priority"] == "P3" and t["ai_triage"]["llm_status"] == "pending"
    due_before = datetime.fromisoformat(t["sla_due"])
    t = tm.enrich(tid)
    assert t["priority"] == "P1" and t["ai_triage"]["llm_status"] == "done"
    assert datetime.fromisoformat(t["sla_due"]) < due_before  # SLA tightened with escalation
    assert any(a["action"] == "ESCALATE" for a in tm.repo.list_audit())


def test_enrichment_never_downgrades(settings):
    tm = make_tm(settings, {"severity": "LOW", "summary": "fine"})
    tid, _ = tm.process_incident(INC)
    assert tm.enrich(tid)["priority"] == "P1"


def test_enrich_skips_resolved(settings):
    tm = make_tm(settings)
    tid, _ = tm.process_incident(INC)
    tm.update(tid, {"status": "CLOSED"}, "it")
    assert tm.enrich(tid) is None


# ---------- event bus ----------
def test_event_bus_fanout_replay_and_slow_client():
    async def scenario():
        bus = EventBus(subscriber_queue_size=3)
        bus.bind(asyncio.get_running_loop())
        q = bus.subscribe()
        for i in range(5):
            bus.publish("x", {"i": i})
        got = [q.get_nowait()["data"]["i"] for _ in range(q.qsize())]
        assert got == [2, 3, 4] and bus.dropped == 2  # slow client lost oldest only
        late = bus.subscribe(last_event_id=3)
        assert [late.get_nowait()["id"] for _ in range(late.qsize())] == [4, 5]
        bus.unsubscribe(q)
        assert bus.subscriber_count == 1
    asyncio.run(scenario())


def test_events_from_worker_threads_reach_loop():
    async def scenario():
        bus = EventBus()
        bus.bind(asyncio.get_running_loop())
        q = bus.subscribe()
        await asyncio.to_thread(bus.publish, "ticket.created", {"id": 1})
        ev = await asyncio.wait_for(q.get(), 1)
        assert ev["type"] == "ticket.created"
    asyncio.run(scenario())


# ---------- engine ----------
def test_engine_enriches_in_background_and_alerts_sla_once(settings):
    reply = {"severity": "CRITICAL", "summary": "AI summary", "recommended_steps": ["x"]}

    async def scenario():
        tm = make_tm(settings, reply)
        eng = RealtimeEngine(tm, sla_interval=3600)
        await eng.start()
        q = tm.bus.subscribe()
        tid, _ = await asyncio.to_thread(tm.process_incident, INC)
        eng.submit_enrichment(tid)
        types = []
        while "ticket.enriched" not in types:
            types.append((await asyncio.wait_for(q.get(), 5))["type"])
        assert types[0] == "ticket.created"
        # The worker publishes ticket.enriched before updating its counters;
        # join() returns only after the job (and its metrics) is complete.
        await asyncio.wait_for(eng.queue.join(), 5)
        assert tm.repo.get_ticket(tid)["summary"] == "AI summary"
        # force a breach and check the watcher alerts exactly once
        tm.repo.set_triage(tid, ai_triage={"llm_status": "done"}, summary="s", severity="CRITICAL",
                           priority="P1", patient_care_impact=True,
                           sla_due=datetime.now(timezone.utc) - timedelta(seconds=1))
        assert await eng.check_sla_once() == [tid]
        assert await eng.check_sla_once() == []
        assert eng.snapshot()["enriched"] == 1 and eng.snapshot()["sla_alerts"] == 1
        await eng.stop()
    asyncio.run(scenario())


def test_engine_queue_full_keeps_rule_triage(settings):
    async def scenario():
        tm = make_tm(replace(settings, llm_enabled=False))
        eng = RealtimeEngine(tm, queue_size=1, sla_interval=3600)
        await eng.start()  # no workers when LLM disabled, so the queue fills
        for i in range(3):
            eng.submit_enrichment(i)
        await asyncio.sleep(0.05)
        assert eng.snapshot()["enrich_dropped"] == 2
        await eng.stop()
    asyncio.run(scenario())


# ---------- stream tokens ----------
def test_stream_token_roundtrip_expiry_and_tamper():
    secret = stream_auth.new_secret()
    tok = stream_auth.issue(secret, "key:abc")
    assert stream_auth.verify(secret, tok) == "key:abc"
    assert stream_auth.verify(stream_auth.new_secret(), tok) is None  # other process / after restart
    assert stream_auth.verify(secret, tok, now=time.time() + 61) is None
    assert stream_auth.verify(secret, tok[:-1] + ("0" if tok[-1] != "0" else "1")) is None
    assert stream_auth.verify(secret, "garbage") is None


# ---------- SSE end to end over a real server ----------
def test_sse_stream_delivers_live_ticket(settings, tmp_path):
    import socket
    import threading

    import httpx
    import uvicorn

    from src.api import create_app

    repo = SQLiteRepository(str(tmp_path / "t.db"))
    repo.init_schema()
    tm = TicketManager(repo, settings, LLMTriageEngine(settings, client=fake_ollama(None)))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(create_app(tm), port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    H = {"X-API-Key": "test-key-123"}
    with httpx.Client(trust_env=False, timeout=5) as c:
        for _ in range(50):
            try:
                c.get(f"{base}/health")
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        assert c.get(f"{base}/events", params={"token": "bad"}).status_code == 401
        token = c.post(f"{base}/stream/token", headers=H).json()["token"]
        got = {}
        with c.stream("GET", f"{base}/events", params={"token": token}) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            ev = None
            t0 = None
            for line in r.iter_lines():
                if line.startswith("event: "):
                    ev = line[7:]
                    if ev == "ready":
                        t0 = time.perf_counter()
                        threading.Thread(target=lambda: c.post(
                            f"{base}/ingest", json={"log_text": "PACS error: archive down"}, headers=H)).start()
                elif line.startswith("data: ") and ev == "ticket.created":
                    got = json.loads(line[6:])["data"]
                    latency = time.perf_counter() - t0
                    break
    server.should_exit = True
    th.join(5)
    assert got["category"] == "PACS/RIS" and got["priority"] == "P1"
    assert latency < 2.0
