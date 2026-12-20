import json

import httpx
import pytest

from src.config import Settings
from src.db import SQLiteRepository
from src.llm_triage import LLMTriageEngine
from src.ticket_manager import TicketManager


def fake_ollama(reply: dict | str | None, status: int = 200):
    """httpx transport that impersonates an Ollama server."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        if reply is None:
            raise httpx.ConnectError("down")
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(status, json={"message": {"content": content}})
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def settings():
    return Settings(db_backend="sqlite", sqlite_path=":memory:", api_key="test-key-123",
                    llm_base_url="http://ollama.test")


@pytest.fixture
def tm(settings):
    repo = SQLiteRepository(":memory:")
    repo.init_schema()
    return TicketManager(repo, settings, LLMTriageEngine(settings, client=fake_ollama(None)))
