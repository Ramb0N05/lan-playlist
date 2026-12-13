"""Process-wide per-family rate limiter with a sliding 60 s window (WP-3).

Pure standard library (deque/dict/time), no third-party packages. The limiter
is a process-wide singleton analog to the quota cooldown store in quota.py; the
configured limits are read from Settings.family_rate_limits_per_min on every
check so tests can monkeypatch the settings.

Config format: "family=limit", comma-separated (e.g. "playlists=10"). Invalid
pairs are ignored with a warning; a family that is not named or has a limit
<= 0 is unlimited.
"""

from __future__ import annotations

import logging
import time
from collections import deque

from .. import config

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60.0


def _now() -> float:
    return time.time()


def parse_family_rate_limits(spec: str | None) -> dict[str, int]:
    """Parse "family=limit" pairs (comma-separated); invalid pairs are skipped
    with a warning."""
    limits: dict[str, int] = {}
    if not spec:
        return limits
    for pair in spec.split(","):
        pair = pair.strip()
        if not pair:
            continue
        family, sep, value = pair.partition("=")
        family = family.strip()
        if not sep or not family:
            logger.warning("ignoring invalid family rate limit pair %r", pair)
            continue
        try:
            limit = int(value.strip())
        except ValueError:
            logger.warning("ignoring invalid family rate limit pair %r", pair)
            continue
        limits[family] = limit
    return limits


class FamilyRateLimiter:
    """Sliding-window limiter: at most `limit` calls per family per 60 s."""

    def __init__(self) -> None:
        self._calls: dict[str, deque[float]] = {}

    def limits(self) -> dict[str, int]:
        return parse_family_rate_limits(config.get_settings().family_rate_limits_per_min)

    def acquire(self, family: str, now: float | None = None) -> float | None:
        """Record one call of `family`. Returns the seconds until a slot frees
        when the configured limit for the 60 s window is already reached (the
        call is NOT recorded in that case), else None."""
        limit = self.limits().get(family, 0)
        if limit <= 0:
            return None  # family not configured or limit <= 0: unlimited
        now = _now() if now is None else now
        window = self._calls.setdefault(family, deque())
        cutoff = now - WINDOW_SECONDS
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= limit:
            return window[0] + WINDOW_SECONDS - now
        window.append(now)
        return None

    def reset(self) -> None:
        self._calls.clear()


# process-wide limiter shared by all SpotifyClient instances
family_limiter = FamilyRateLimiter()
