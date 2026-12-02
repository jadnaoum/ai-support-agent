"""Signed session cookie: <payload b64>.<HMAC-SHA256 b64>, keyed by SESSION_SECRET.

The payload holds the tester id, their session_version and an expiry. Bumping
a tester's session_version (password reset, disable) invalidates every cookie
issued before it.
"""
import base64
import hashlib
import hmac
import json
import time
from typing import Optional

from backend.config import get_settings

COOKIE_NAME = "sa_session"


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload: str) -> str:
    key = get_settings().session_secret.encode("utf-8")
    return _b64e(hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest())


def max_age_seconds() -> int:
    return get_settings().session_max_age_days * 86400


def make_token(tester_id: str, session_version: int, now: Optional[float] = None) -> str:
    exp = int((now or time.time()) + max_age_seconds())
    payload = _b64e(json.dumps({"t": tester_id, "v": session_version, "exp": exp}).encode("utf-8"))
    return f"{payload}.{_sign(payload)}"


def read_token(token: Optional[str], now: Optional[float] = None) -> Optional[dict]:
    """The payload if the token is genuine and unexpired, else None."""
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(payload)):
        return None
    try:
        data = json.loads(_b64d(payload))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("exp", 0) < (now or time.time()):
        return None
    return data
