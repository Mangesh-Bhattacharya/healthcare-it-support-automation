"""Background workers for the real-time pipeline.

* LLM enrichment workers drain a bounded queue so a slow model never blocks
  ingest. If the queue is full, the ticket keeps its rule triage (counted in
  metrics) rather than stalling the collector.
* The SLA watcher publishes ``sla.breached`` exactly once per ticket the moment
  its clock runs out, so consoles can alert without polling.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from .ticket_manager import TicketManager

log = logging.getLogger("hcit.realtime")


class RealtimeEngine:
    def __init__(self, tm: TicketManager, *, llm_workers: int = 1, queue_size: int = 1000,
                 sla_interval: float = 5.0):
        self.tm = tm
        self.llm_workers = llm_workers
        self.queue_size = queue_size
        self.sla_interval = sla_interval
        self.queue: asyncio.Queue | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self._tasks: list[asyncio.Task] = []
        self._breached: set[int] = set()
        self.metrics = {"enriched": 0, "enrich_dropped": 0, "enrich_errors": 0,
                        "last_enrich_ms": None, "ingest_lines": 0, "last_ingest_ms": None,
                        "sla_alerts": 0, "started_at": None}

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.queue = asyncio.Queue(maxsize=self.queue_size)
        self.tm.bus.bind(self.loop)
        self.metrics["started_at"] = datetime.now(timezone.utc).isoformat()
        if self.tm.s.llm_enabled:
            self._tasks += [asyncio.create_task(self._enrich_worker(i)) for i in range(self.llm_workers)]
        self._tasks.append(asyncio.create_task(self._sla_watcher()))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    # Called from sync request threads.
    def submit_enrichment(self, ticket_id: int) -> None:
        if not self.loop or not self.queue:
            return
        self.loop.call_soon_threadsafe(self._put, ticket_id, time.perf_counter())

    def _put(self, ticket_id: int, t0: float) -> None:
        try:
            self.queue.put_nowait((ticket_id, t0))
        except asyncio.QueueFull:
            self.metrics["enrich_dropped"] += 1
            log.warning("LLM queue full; ticket %s keeps rule triage", ticket_id)

    async def _enrich_worker(self, n: int) -> None:
        while True:
            ticket_id, t0 = await self.queue.get()
            try:
                await asyncio.to_thread(self.tm.enrich, ticket_id)
                self.metrics["enriched"] += 1
                self.metrics["last_enrich_ms"] = round((time.perf_counter() - t0) * 1000)
            except Exception:  # noqa: BLE001 - a worker must survive one bad ticket
                self.metrics["enrich_errors"] += 1
                log.exception("enrichment failed for ticket %s", ticket_id)
            finally:
                self.queue.task_done()

    async def check_sla_once(self) -> list[int]:
        breaches = await asyncio.to_thread(self.tm.sla_breaches)
        fresh = []
        for t in breaches:
            if t["id"] not in self._breached:
                self._breached.add(t["id"])
                fresh.append(t["id"])
                self.metrics["sla_alerts"] += 1
                self.tm.bus.publish("sla.breached", {"id": t["id"], "priority": t["priority"],
                                                     "summary": t["summary"], "sla_due": t["sla_due"]})
        return fresh

    async def _sla_watcher(self) -> None:
        while True:
            try:
                await self.check_sla_once()
            except Exception:  # noqa: BLE001
                log.exception("SLA watcher error")
            await asyncio.sleep(self.sla_interval)

    def snapshot(self) -> dict:
        return {**self.metrics,
                "llm_queue_depth": self.queue.qsize() if self.queue else 0,
                "subscribers": self.tm.bus.subscriber_count,
                "events_dropped_slow_clients": self.tm.bus.dropped}
