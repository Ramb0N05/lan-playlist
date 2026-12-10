"""Login rate limiting with exponential backoff (ANF-123).

After LOGIN_MAX_FAILURES (5) failed attempts per username or IP, the lockout
duration grows exponentially: 2^failures seconds (capped). A successful login
resets the counter. The 6th failure inside the backoff window returns the
remaining wait time (HTTP 429).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

MAX_BACKOFF_SEC = 3600
BASE_BACKOFF_SEC = 2


@dataclass
class LoginAttempt:
    failures: int = 0
    locked_until: float = 0.0


@dataclass
class RateLimiter:
    attempts: dict[str, LoginAttempt] = field(default_factory=dict)
    max_failures: int = 5

    def _entry(self, key: str) -> LoginAttempt:
        return self.attempts.setdefault(key, LoginAttempt())

    def check(self, key: str, now: float | None = None) -> float:
        """Return remaining lockout seconds (0 if allowed)."""
        now = now if now is not None else time.time()
        entry = self._entry(key)
        if entry.locked_until > now:
            return entry.locked_until - now
        return 0.0

    def record_failure(self, key: str, now: float | None = None) -> float:
        """Record a failed login; returns the new lockout duration in seconds."""
        now = now if now is not None else time.time()
        entry = self._entry(key)
        entry.failures += 1
        # ANF-123: first max_failures failures answer 401, from the next one on the backoff applies (429)
        if entry.failures > self.max_failures:
            backoff = min(BASE_BACKOFF_SEC ** (entry.failures - self.max_failures), MAX_BACKOFF_SEC)
            entry.locked_until = now + backoff
            return backoff
        return 0.0

    def record_success(self, key: str) -> None:
        self.attempts.pop(key, None)


rate_limiter = RateLimiter()
