from pathlib import Path

from src.log_analyzer import LogAnalyzer

LOGS = Path(__file__).resolve().parent.parent / "logs" / "sample_logs"


def test_detects_oracle_pacs_disk():
    a = LogAnalyzer()
    inc = a.parse_logs((LOGS / "application.log").read_text())
    types = {i["type"] for i in inc}
    assert {"database_down", "service_crash", "disk_full", "memory_issue"} <= types
    assert all(i["timestamp"].startswith("2026-12-18") for i in inc)


def test_info_lines_ignored():
    assert LogAnalyzer().parse_logs("2026-01-01 10:00:00 INFO backup ok") == []


def test_timeout_word_boundary():
    a = LogAnalyzer()
    assert a.parse_logs("2026-01-01 10:00:00 request timed out to host")
    assert a.parse_logs("2026-01-01 10:00:00 setting timeoutsMs=5") == []


def test_stats_reset_between_runs():
    a = LogAnalyzer()
    a.parse_logs("ORA-00600 internal error")
    a.parse_logs("ORA-00600 internal error")
    assert a.get_statistics()["by_severity"] == {"CRITICAL": 1}


def test_windows_timestamp_and_empty():
    a = LogAnalyzer()
    inc = a.parse_logs((LOGS / "windows_event.log").read_text())
    assert inc[0]["timestamp"] == "12/18/2026 07:30:12"
    assert a.parse_logs("") == []
