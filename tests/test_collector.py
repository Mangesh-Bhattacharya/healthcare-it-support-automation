import asyncio
import json
import os

import httpx

from src.collector import FileTail, Shipper, _SyslogProtocol


def test_tail_follows_appends_rotation_and_truncation(tmp_path):
    p = tmp_path / "app.log"
    p.write_text("old line before start\n")
    t = FileTail(str(p))
    assert t.read_new_lines() == []          # starts at end: no history replay
    with open(p, "a") as f:
        f.write("line one\nline tw")
    assert t.read_new_lines() == ["line one"]  # partial line held back
    with open(p, "a") as f:
        f.write("o\n")
    assert t.read_new_lines() == ["line two"]
    os.rename(p, tmp_path / "app.log.1")      # rotation: new inode
    p.write_text("after rotate\n")
    assert t.read_new_lines() == ["after rotate"]
    p.write_text("")                           # truncation
    with open(p, "a") as f:
        f.write("after truncate\n")
    assert t.read_new_lines() == ["after truncate"]


def test_tail_utf8_split_across_reads(tmp_path):
    p = tmp_path / "u.log"
    p.write_bytes(b"")
    t = FileTail(str(p))
    t.read_new_lines()
    data = "Patient chart sync échoué\n".encode()
    cut = data.index("é".encode()) + 1
    with open(p, "ab") as f:
        f.write(data[:cut])
    assert t.read_new_lines() == []
    with open(p, "ab") as f:
        f.write(data[cut:])
    assert t.read_new_lines() == ["Patient chart sync échoué"]


def test_tail_missing_file_then_created(tmp_path):
    t = FileTail(str(tmp_path / "later.log"), from_start=True)
    assert t.read_new_lines() == []
    (tmp_path / "later.log").write_text("hello\n")
    assert t.read_new_lines() == ["hello"]


def test_shipper_batches_retries_and_bounds_buffer():
    calls = {"n": 0, "bodies": []}

    def handler(req: httpx.Request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("down")
        calls["bodies"].append(json.loads(req.content))
        return httpx.Response(201, json={"created": 1, "recurred": 0, "processing_ms": 1.0})

    async def scenario():
        sh = Shipper(api="http://api", api_key="k", source="host-1", buffer_lines=3,
                     flush_interval=0.01)
        sh.add(["a", "b", "c", "d"])            # buffer holds 3: oldest dropped
        assert sh.dropped == 1
        stop = asyncio.Event()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = asyncio.create_task(sh.run(client, stop))
            for _ in range(200):
                if sh.shipped == 3:
                    break
                await asyncio.sleep(0.02)
            stop.set()
            await asyncio.wait_for(task, 5)
        return sh

    sh = asyncio.run(scenario())
    assert sh.shipped == 3
    assert calls["bodies"][0] == {"log_text": "b\nc\nd", "source": "host-1"}


def test_syslog_strips_priority():
    sh = Shipper(api="x", api_key="k", source="s")
    _SyslogProtocol(sh).datagram_received(b"<34>1 ORA-00600 internal error\n<13>disk full", ("1.2.3.4", 514))
    assert list(sh.buf) == ["ORA-00600 internal error", "disk full"]


def test_parse_args_has_no_posix_only_calls(monkeypatch):
    """os.uname() does not exist on Windows; the default --source must not need it."""
    import os

    from src.collector import parse_args
    monkeypatch.delattr(os, "uname", raising=False)
    a = parse_args(["--file", "x.log"])
    assert a.source and " " not in a.source


def test_tail_does_not_hold_the_file_open(tmp_path):
    """The writer must be able to rename (rotate) and delete its log between polls,
    which Windows refuses while another process holds a handle."""
    p = tmp_path / "held.log"
    p.write_text("a\n")
    t = FileTail(str(p), from_start=True)
    assert t.read_new_lines() == ["a"]
    os.replace(p, tmp_path / "held.log.1")   # would raise PermissionError on Windows if held
    os.remove(tmp_path / "held.log.1")
    p.write_text("b\n")
    assert t.read_new_lines() == ["b"]
