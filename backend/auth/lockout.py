"""Login brute-force protection: after N failed logins for a username, or from
one IP, within the window, further attempts are refused until it passes.

Kept in memory: the online deploy is a single instance, and a restart only
resets the counters (it can't unlock anything an attacker couldn't wait out).
"""
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional

from backend.config import get_settings

_failures: Dict[str, Deque[float]] = defaultdict(deque)


def _window() -> float:
    return get_settings().login_lockout_minutes * 60


def _prune(key: str, now: float) -> Deque[float]:
    q = _failures[key]
    while q and q[0] <= now - _window():
        q.popleft()
    return q


def locked_for(keys, now: Optional[float] = None) -> int:
    """Seconds until the first locked key unlocks; 0 when none is locked."""
    now = now or time.time()
    wait = 0
    for key in keys:
        q = _prune(key, now)
        if len(q) >= get_settings().login_max_failures:
            wait = max(wait, int(q[0] + _window() - now) + 1)
    return wait


def record_failure(keys, now: Optional[float] = None) -> None:
    now = now or time.time()
    for key in keys:
        _prune(key, now).append(now)


def clear(keys) -> None:
    for key in keys:
        _failures.pop(key, None)


def reset_all() -> None:
    """Tests only."""
    _failures.clear()
