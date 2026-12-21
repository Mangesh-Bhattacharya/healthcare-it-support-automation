"""Log collector agent: tails log files and/or receives syslog, ships lines to the API
in near real time.

    export HCIT_API_KEY=...
    python -m src.collector --api http://hcit-api:8000 \\
        --file /var/log/ris/app.log --file /var/log/pacs/archive.log \\
        --syslog-udp 5514 --source ris-app-01

* Follows files like ``tail -F``: survives rotation (new inode) and truncation.
* Starts at the end of each file unless --from-start, so a restart does not
  replay old history.
* Batches lines (flush every 250 ms or 200 lines) to keep latency low without a
  request per line.
* If the API is unreachable it retries with backoff and holds up to
  --buffer-lines lines, dropping the oldest beyond that (and saying so).
* Syslog over UDP is unauthenticated and unencrypted: bind it to the
  management network only, or use a local relay (rsyslog/syslog-ng with TLS).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import socket
from collections import deque
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("hcit.collector")
_SYSLOG_PRI = re.compile(r"^<\d{1,3}>(?:1 )?")


@dataclass
class FileTail:
    """Follows one log file. The file is opened only for the duration of each read,
    never held between polls: on Windows an open handle stops the writing
    application from rotating (renaming) its log, and it keeps deleted files alive
    on Linux."""
    path: str
    from_start: bool = False
    _started: bool = False
    _inode: int | None = None
    _partial: bytes = b""
    _sig: bytes = b""      # last bytes consumed, to detect truncate-and-refill
    _pos: int = 0

    def _reset(self, inode: int, pos: int, fh) -> None:
        self._inode, self._pos, self._partial = inode, pos, b""
        start = max(0, pos - 64)
        fh.seek(start)
        self._sig = fh.read(pos - start) if pos else b""

    def _replaced(self, fh, size: int) -> bool:
        if size < self._pos:
            return True
        if self._sig:
            fh.seek(self._pos - len(self._sig))
            if fh.read(len(self._sig)) != self._sig:
                return True
        return False

    def read_new_lines(self) -> list[str]:
        try:
            with open(self.path, "rb") as fh:
                st = os.fstat(fh.fileno())
                if not self._started:
                    self._started = True
                    self._reset(st.st_ino, 0 if self.from_start else st.st_size, fh)
                elif st.st_ino != self._inode or self._replaced(fh, st.st_size):
                    self._reset(st.st_ino, 0, fh)  # rotated or truncated: read the new file from the top
                fh.seek(self._pos)
                raw = fh.read()
        except FileNotFoundError:
            if not self._started:
                self._started = True   # a file created later is read from its start
                self._inode, self._pos = None, 0
            return []
        if not raw:
            return []
        self._pos += len(raw)
        self._sig = (self._sig + raw)[-64:]
        lines = (self._partial + raw).split(b"\n")
        self._partial = lines.pop()  # unfinished last line (bytes, so UTF-8 is never split)
        out = (ln.decode("utf-8", errors="replace").rstrip("\r") for ln in lines)
        return [ln for ln in out if ln.strip()]


@dataclass
class Shipper:
    api: str
    api_key: str
    source: str
    buffer_lines: int = 50_000
    batch_lines: int = 200
    flush_interval: float = 0.25
    buf: deque = field(default_factory=deque)
    dropped: int = 0
    shipped: int = 0

    def add(self, lines: list[str]) -> None:
        for ln in lines:
            if len(self.buf) >= self.buffer_lines:
                self.buf.popleft()
                self.dropped += 1
            self.buf.append(ln[:4000])

    async def run(self, client: httpx.AsyncClient, stop: asyncio.Event) -> None:
        backoff = 0.5
        while not stop.is_set() or self.buf:
            if not self.buf:
                await asyncio.sleep(self.flush_interval)
                continue
            batch = [self.buf[i] for i in range(min(self.batch_lines, len(self.buf)))]
            try:
                r = await client.post(f"{self.api}/ingest",
                                      json={"log_text": "\n".join(batch), "source": self.source},
                                      headers={"X-API-Key": self.api_key})
                if r.status_code in (401, 403, 422):
                    log.error("API rejected batch (%s): %s", r.status_code, r.text[:200])
                    for _ in batch:
                        self.buf.popleft()
                    continue
                r.raise_for_status()
                for _ in batch:
                    self.buf.popleft()
                self.shipped += len(batch)
                body = r.json()
                if body.get("created") or body.get("recurred"):
                    log.info("shipped %d lines: %d new tickets, %d recurrences (%.1f ms)",
                             len(batch), body["created"], body["recurred"], body["processing_ms"])
                backoff = 0.5
            except httpx.HTTPError as e:
                if stop.is_set():
                    break
                log.warning("API unreachable (%s); retrying in %.1fs, %d lines buffered",
                            e.__class__.__name__, backoff, len(self.buf))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)


class _SyslogProtocol(asyncio.DatagramProtocol):
    def __init__(self, shipper: Shipper):
        self.shipper = shipper

    def datagram_received(self, data: bytes, addr) -> None:
        text = data.decode("utf-8", errors="replace").strip()
        self.shipper.add([_SYSLOG_PRI.sub("", ln) for ln in text.splitlines() if ln.strip()])


async def run(args: argparse.Namespace, stop: asyncio.Event | None = None) -> Shipper:
    stop = stop or asyncio.Event()
    api_key = os.environ.get("HCIT_API_KEY", "")
    if not api_key:
        raise SystemExit("HCIT_API_KEY must be set")
    shipper = Shipper(api=args.api.rstrip("/"), api_key=api_key, source=args.source,
                      buffer_lines=args.buffer_lines, flush_interval=args.flush_interval)
    tails = [FileTail(p, from_start=args.from_start) for p in args.file]
    transport = None
    if args.syslog_udp:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _SyslogProtocol(shipper), local_addr=(args.syslog_bind, args.syslog_udp))
        log.info("listening for syslog on udp://%s:%d", args.syslog_bind, args.syslog_udp)

    async def poll_files():
        while not stop.is_set():
            for t in tails:
                shipper.add(t.read_new_lines())
            await asyncio.sleep(args.poll_interval)

    # trust_env=False: talk to the internal API directly, never via an outbound proxy.
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        await asyncio.gather(poll_files(), shipper.run(client, stop))
    if transport:
        transport.close()
    return shipper


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ship hospital system logs to the HCIT API in real time")
    p.add_argument("--api", default="http://localhost:8000")
    p.add_argument("--file", action="append", default=[], help="log file to follow (repeatable)")
    p.add_argument("--from-start", action="store_true", help="read existing file content first")
    p.add_argument("--syslog-udp", type=int, default=0, help="UDP port for syslog (0 = off)")
    p.add_argument("--syslog-bind", default="127.0.0.1")
    p.add_argument("--source", default=socket.gethostname()[:64].replace(" ", "-") or "collector")
    p.add_argument("--poll-interval", type=float, default=0.2)
    p.add_argument("--flush-interval", type=float, default=0.25)
    p.add_argument("--buffer-lines", type=int, default=50_000)
    a = p.parse_args(argv)
    if not a.file and not a.syslog_udp:
        p.error("give at least one --file or --syslog-udp")
    return a


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        pass
