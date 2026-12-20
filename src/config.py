"""Configuration loading: YAML defaults overlaid by environment variables.

Secrets (DB passwords, API keys) are read from the environment only and are
never written to config files or logs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config" / "config.yaml"


@dataclass(frozen=True)
class Settings:
    db_backend: str = "sqlite"
    sqlite_path: str = str(ROOT / "data" / "tickets.db")
    oracle_dsn: str = "localhost:1521/FREEPDB1"
    oracle_user: str = "hcit_app"
    oracle_password: str = field(default="", repr=False)
    pool_min: int = 1
    pool_max: int = 4
    llm_enabled: bool = True
    llm_base_url: str = "http://localhost:11434"
    llm_model: str = "llama3.1:8b"
    llm_timeout: float = 20.0
    llm_temperature: float = 0.0
    api_key: str = field(default="", repr=False)
    sla_minutes: dict = field(
        default_factory=lambda: {"CRITICAL": 15, "HIGH": 60, "MEDIUM": 240, "LOW": 1440}
    )


def load_settings(path: Path | str | None = None) -> Settings:
    cfg: dict = {}
    p = Path(path) if path else DEFAULT_CONFIG
    if p.exists():
        cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    db = cfg.get("database", {}) or {}
    llm = cfg.get("llm", {}) or {}
    env = os.environ.get

    sqlite_path = env("HCIT_SQLITE_PATH", db.get("sqlite_path", "data/tickets.db"))
    if not os.path.isabs(sqlite_path) and sqlite_path != ":memory:":
        sqlite_path = str(ROOT / sqlite_path)

    return Settings(
        db_backend=env("HCIT_DB_BACKEND", db.get("backend", "sqlite")).lower(),
        sqlite_path=sqlite_path,
        oracle_dsn=env("HCIT_ORACLE_DSN", db.get("oracle_dsn", "localhost:1521/FREEPDB1")),
        oracle_user=env("HCIT_ORACLE_USER", db.get("oracle_user", "hcit_app")),
        oracle_password=env("HCIT_ORACLE_PASSWORD", ""),
        pool_min=int(db.get("pool_min", 1)),
        pool_max=int(db.get("pool_max", 4)),
        llm_enabled=env("HCIT_LLM_ENABLED", str(llm.get("enabled", True))).lower() == "true",
        llm_base_url=env("HCIT_LLM_BASE_URL", llm.get("base_url", "http://localhost:11434")),
        llm_model=env("HCIT_LLM_MODEL", llm.get("model", "llama3.1:8b")),
        llm_timeout=float(llm.get("timeout_seconds", 20)),
        llm_temperature=float(llm.get("temperature", 0.0)),
        api_key=env("HCIT_API_KEY", ""),
        sla_minutes=cfg.get("sla_minutes")
        or {"CRITICAL": 15, "HIGH": 60, "MEDIUM": 240, "LOW": 1440},
    )
