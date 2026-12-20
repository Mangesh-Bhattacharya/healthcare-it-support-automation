"""Short-lived tokens for the live event stream.

Browsers' EventSource cannot send custom headers, so the console trades its
API key (sent in a header) for a token that is valid for 60 seconds and only
for opening /events. The API key itself never appears in a URL or access log.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

TTL_SECONDS = 60


def _key(api_key: str) -> bytes:
    return hashlib.sha256(b"hcit-stream:" + api_key.encode()).digest()


def issue(api_key: str, actor: str, now: float | None = None) -> str:
    exp = int((now or time.time()) + TTL_SECONDS)
    body = f"{exp}:{actor}".encode()
    sig = hmac.new(_key(api_key), body, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(body).decode().rstrip("=") + "." + sig


def verify(api_key: str, token: str, now: float | None = None) -> str | None:
    """Returns the actor if valid, else None."""
    if not api_key or not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    try:
        body = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
    except (ValueError, TypeError):
        return None
    expected = hmac.new(_key(api_key), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    exp_s, _, actor = body.decode(errors="replace").partition(":")
    if not exp_s.isdigit() or int(exp_s) < (now or time.time()):
        return None
    return actor
