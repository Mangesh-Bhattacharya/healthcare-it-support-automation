"""Short-lived tokens for the live event stream.

Browsers' EventSource cannot send custom headers, so the console trades its
API key (sent in a header) for a token valid for 60 seconds and only for
opening /events. The API key never appears in a URL or access log.

Tokens are signed with a random secret generated when the API process starts
(``new_secret``), so they are independent of the API key and stop working on
restart. That fits the single-process design of the live stream; with several
replicas, share one secret through the environment.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

TTL_SECONDS = 60


def new_secret() -> bytes:
    return secrets.token_bytes(32)


def issue(secret: bytes, actor: str, now: float | None = None) -> str:
    exp = int((now or time.time()) + TTL_SECONDS)
    body = f"{exp}:{actor}".encode()
    sig = hmac.new(secret, body, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(body).decode().rstrip("=") + "." + sig


def verify(secret: bytes, token: str, now: float | None = None) -> str | None:
    """Returns the actor if the token is authentic and unexpired, else None."""
    if not secret or not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    try:
        body = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
    except (ValueError, TypeError):
        return None
    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    exp_s, _, actor = body.decode(errors="replace").partition(":")
    if not exp_s.isdigit() or int(exp_s) < (now or time.time()):
        return None
    return actor
