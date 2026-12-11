"""MOD-130: in-memory ring buffer for daemon log entries, transported to the
backend inside the light heartbeat payload.

Every entry carries a monotonically increasing seq (per daemon start) and the
boot_id (daemon start time), so the backend can deduplicate and acknowledge:
the light beat sends all entries newer than the backend's last log_ack (max 100
per beat), the backend answers with "log_ack" (highest stored seq) and confirmed
entries are deleted here. Secrets (the device token) are redacted before an
entry enters the buffer, so they are never logged and never transported.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timezone

DEFAULT_CAPACITY = 500
MAX_ENTRIES_PER_BEAT = 100


class LogRingBuffer(logging.Handler):
    def __init__(self, capacity: int = DEFAULT_CAPACITY, secrets: tuple[str, ...] = ()):
        super().__init__()
        self.capacity = capacity
        self.boot_id = datetime.now(timezone.utc).isoformat()  # one boot_id per daemon start
        self._seq = 0
        self._entries: deque[dict] = deque()
        self._lock = threading.Lock()
        self._secrets = tuple(s for s in secrets if s)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            for secret in self._secrets:
                message = message.replace(secret, "***")
            entry = {
                "seq": 0,
                "boot_id": self.boot_id,
                "ts": datetime.now(timezone.utc).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": message,
            }
            with self._lock:
                self._seq += 1
                entry["seq"] = self._seq
                self._entries.append(entry)
                while len(self._entries) > self.capacity:
                    self._entries.popleft()
        except Exception:
            self.handleError(record)

    def entries_since(self, ack_seq: int, limit: int = MAX_ENTRIES_PER_BEAT) -> list[dict]:
        """All entries with seq > ack_seq, newest last, bounded to `limit`."""
        with self._lock:
            return [dict(e) for e in self._entries if e["seq"] > ack_seq][:limit]

    def ack(self, seq: int) -> None:
        """Delete all entries confirmed by the backend (seq <= ack)."""
        with self._lock:
            while self._entries and self._entries[0]["seq"] <= seq:
                self._entries.popleft()
