"""MOD-130: in-memory log stores.

- BackendLogHandler: ring buffer on the app root logger (capacity 1000) for
  the container view; container STDOUT logging is unchanged.
- Daemon log store: per-device bounded store (1000 entries per device),
  deduplicated by (boot_id, seq), fed from the heartbeat "log" field. Stored
  outside last_report_json (no keep-last-known merge for log entries).
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timezone

BACKEND_LOG_CAPACITY = 1000
DAEMON_LOG_CAPACITY_PER_DEVICE = 1000
MAX_LIMIT = 1000


class BackendLogHandler(logging.Handler):
    def __init__(self, capacity: int = BACKEND_LOG_CAPACITY):
        super().__init__()
        self.capacity = capacity
        self._entries: deque[dict] = deque()
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": self.format(record),
            }
            with self._lock:
                self._entries.append(entry)
                while len(self._entries) > self.capacity:
                    self._entries.popleft()
        except Exception:
            self.handleError(record)

    def entries(self, limit: int = 100) -> list[dict]:
        """Newest first, bounded to limit."""
        with self._lock:
            return [dict(e) for e in list(self._entries)[-limit:][::-1]]


_backend_handler = BackendLogHandler()


def attach_backend_handler() -> None:
    """Attach the ring buffer to the root logger exactly once."""
    root = logging.getLogger()
    if not any(isinstance(h, BackendLogHandler) for h in root.handlers):
        root.addHandler(_backend_handler)


def backend_logs(limit: int = 100) -> list[dict]:
    return _backend_handler.entries(min(max(1, limit), MAX_LIMIT))


_lock = threading.Lock()
_daemon_logs: dict[int, deque] = {}
_daemon_seen: dict[int, set] = {}


def record_daemon_logs(device_id: int, entries: list) -> int:
    """Store daemon log entries for a device, deduplicated by (boot_id, seq).
    Returns the highest seq stored (the log_ack for the daemon)."""
    max_seq = 0
    with _lock:
        store = _daemon_logs.setdefault(device_id, deque(maxlen=DAEMON_LOG_CAPACITY_PER_DEVICE))
        seen = _daemon_seen.setdefault(device_id, set())
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            seq = entry.get("seq")
            key = (entry.get("boot_id"), seq)
            if key in seen:
                if isinstance(seq, int):
                    max_seq = max(max_seq, seq)
                continue
            seen.add(key)
            store.append(
                {
                    "device_id": device_id,
                    "boot_id": entry.get("boot_id"),
                    "seq": seq,
                    "ts": entry.get("ts"),
                    "level": entry.get("level"),
                    "logger": entry.get("logger"),
                    "message": entry.get("message"),
                }
            )
            if isinstance(seq, int):
                max_seq = max(max_seq, seq)
        if len(seen) > 2 * DAEMON_LOG_CAPACITY_PER_DEVICE:
            _daemon_seen[device_id] = seen = {(e.get("boot_id"), e.get("seq")) for e in store}
    return max_seq


def daemon_logs(limit: int = 100) -> list[dict]:
    """All stored daemon log entries across devices, newest first, bounded."""
    with _lock:
        all_entries = [dict(e) for dq in _daemon_logs.values() for e in dq]
    all_entries.sort(key=lambda e: (e.get("ts") or "", e.get("seq") or 0))
    return all_entries[-min(max(1, limit), MAX_LIMIT):][::-1]


def reset() -> None:
    """Test helper: clear all in-memory log state."""
    with _lock:
        _daemon_logs.clear()
        _daemon_seen.clear()
        _backend_handler._entries.clear()
