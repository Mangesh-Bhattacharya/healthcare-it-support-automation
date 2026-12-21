"""In-process event bus that fans ticket events out to live subscribers (SSE clients).

* publish() is thread-safe: FastAPI runs sync endpoints in a thread pool, so
  events are handed to the event loop with call_soon_threadsafe.
* Each subscriber has a bounded queue. A slow client loses its oldest events
  instead of slowing the pipeline down; on reconnect it re-syncs from the API.
* A short history lets a reconnecting client resume with Last-Event-ID.

Single-process by design. To run several API replicas, swap this class for one
backed by Oracle Advanced Queuing or Redis pub/sub with the same interface.
"""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any


class EventBus:
    def __init__(self, subscriber_queue_size: int = 500, history_size: int = 500):
        self._subs: set[asyncio.Queue] = set()
        self._history: deque[dict] = deque(maxlen=history_size)
        self._qsize = subscriber_queue_size
        self._seq = 0
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.dropped = 0

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)

    def publish(self, event_type: str, data: dict[str, Any]) -> dict:
        with self._lock:
            self._seq += 1
            event = {"id": self._seq, "type": event_type, "data": data,
                     "ts": datetime.now(timezone.utc).isoformat()}
            self._history.append(event)
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                self._fanout(event)
            else:
                loop.call_soon_threadsafe(self._fanout, event)
        return event

    def _fanout(self, event: dict) -> None:
        for q in list(self._subs):
            if q.full():
                try:
                    q.get_nowait()
                    self.dropped += 1
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(event)

    def subscribe(self, last_event_id: int | None = None) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self._qsize)
        if last_event_id is not None:
            with self._lock:
                backlog = [e for e in self._history if e["id"] > last_event_id]
            for e in backlog[-self._qsize:]:
                q.put_nowait(e)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)
