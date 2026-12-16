"""MOD-130 + E1: persistent log stores in the app SQLite DB.

- Backend log: rows in backend_log_entries, fed by BackendLogHandler on the app
  root logger; container STDOUT logging is unchanged.
- Daemon log: rows in daemon_log_entries, deduplicated by (device_id, boot_id,
  seq) via a UNIQUE constraint, fed from the heartbeat "log" field. Stored
  outside last_report_json (no keep-last-known merge for log entries).

E1: both stores survive a restart (plain SQLite tables) and keep entries for 24 h
(LOG_RETENTION_SEC); older entries are purged on every write. Audit log rows
(AuditLog) are never purged - they stay for the whole event.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import text

BACKEND_LOG_CAPACITY = 1000
DAEMON_LOG_CAPACITY_PER_DEVICE = 1000
MAX_LIMIT = 1000
# E1: retention window for backend and daemon log entries (24 h)
LOG_RETENTION_SEC = 24 * 3600

# MOD-374: exact level values accepted by the log filters; anything else is ignored
LOG_LEVELS = ("ERROR", "WARNING", "INFO", "DEBUG")

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS backend_log_entries ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "ts TEXT NOT NULL, ts_epoch REAL NOT NULL, "
    "level TEXT, logger TEXT, message TEXT)",
    "CREATE INDEX IF NOT EXISTS ix_backend_log_ts ON backend_log_entries (ts_epoch)",
    "CREATE TABLE IF NOT EXISTS daemon_log_entries ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "device_id INTEGER NOT NULL, boot_id TEXT, seq INTEGER, "
    "ts TEXT, ts_epoch REAL NOT NULL, "
    "level TEXT, logger TEXT, message TEXT, "
    "CONSTRAINT uq_daemon_log_device_boot_seq UNIQUE (device_id, boot_id, seq))",
    "CREATE INDEX IF NOT EXISTS ix_daemon_log_ts ON daemon_log_entries (ts_epoch)",
)


def _entry_matches(entry: dict, level: str | None, logger_filter: str | None, q: str | None, device_id: int | None = None) -> bool:
    """MOD-374: server-side log filter. level is exact (ERROR/WARNING/INFO/DEBUG,
    empty or invalid = all), logger and q are case-insensitive substrings, device_id
    is an exact int match (daemon logs only). Invalid values never raise."""
    lvl = (level or "").strip()
    if lvl:
        if lvl.upper() in LOG_LEVELS and entry.get("level") != lvl.upper():
            return False
    lg = (logger_filter or "").strip()
    if lg and lg.lower() not in (entry.get("logger") or "").lower():
        return False
    needle = (q or "").strip()
    if needle and needle.lower() not in (entry.get("message") or "").lower():
        return False
    if device_id is not None and entry.get("device_id") != device_id:
        return False
    return True


def _now_epoch() -> float:
    return datetime.now(timezone.utc).timestamp()


def _ts_epoch(ts) -> float:
    """Best-effort epoch for a stored/provided ISO ts; unparsable -> now."""
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str) and ts:
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return _now_epoch()


def _logs_db_url() -> str:
    """E1: the log store lives in its own SQLite file next to the app DB
    (app.db -> app-logs.db), so log writes never contend with an open request
    transaction on the app database."""
    from ..config import get_settings

    url = get_settings().database_url
    if url.startswith("sqlite:///") and not url.endswith(":memory:"):
        return url[: -len(".db")] + "-logs.db" if url.endswith(".db") else url + "-logs"
    return "sqlite:////tmp/lan-playlist-logs.db"


_log_engine = None
_log_session_factory = None


def _log_session():
    """A session on the dedicated log-store engine with the tables ensured."""
    global _log_engine, _log_session_factory
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker

    if _log_engine is None:
        _log_engine = create_engine(_logs_db_url(), connect_args={"check_same_thread": False, "timeout": 30}, future=True)

        @event.listens_for(_log_engine, "connect")
        def _wal(dbapi_connection, _record):
            cur = dbapi_connection.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            # D-567: per-connection busy timeout so a log write waits for the SQLite
            # write lock instead of failing with "database is locked"
            cur.execute("PRAGMA busy_timeout=10000")
            cur.close()

        _log_session_factory = sessionmaker(bind=_log_engine, autoflush=False, expire_on_commit=False)
    with _log_engine.connect() as conn:
        for stmt in _SCHEMA:
            conn.execute(text(stmt))
        conn.commit()
    return _log_session_factory()


def _session():
    return _log_session()


def _purge_expired(db) -> None:
    """E1: drop backend/daemon log entries older than LOG_RETENTION_SEC."""
    cutoff = time.time() - LOG_RETENTION_SEC
    db.execute(text("DELETE FROM backend_log_entries WHERE ts_epoch < :c"), {"c": cutoff})
    db.execute(text("DELETE FROM daemon_log_entries WHERE ts_epoch < :c"), {"c": cutoff})


class BackendLogHandler(logging.Handler):
    """E1: appends to the persistent backend_log_entries table (purged to 24 h)."""

    def __init__(self, capacity: int = BACKEND_LOG_CAPACITY):
        super().__init__()
        self.capacity = capacity  # kept for API compatibility; retention is time-based (E1)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            ts = datetime.now(timezone.utc).isoformat()
            db = _session()
            try:
                with _lock:
                    db.execute(
                        text("INSERT INTO backend_log_entries (ts, ts_epoch, level, logger, message) VALUES (:ts,:e,:lvl,:lg,:msg)"),
                        {"ts": ts, "e": _now_epoch(), "lvl": record.levelname, "lg": record.name, "msg": self.format(record)},
                    )
                    _purge_expired(db)
                    db.commit()
            finally:
                db.close()
        except Exception:
            self.handleError(record)

    def entries(self, limit: int = 100) -> list[dict]:
        """Newest first, bounded to limit (read from the persistent store)."""
        db = _session()
        try:
            rows = db.execute(
                text("SELECT ts, level, logger, message FROM backend_log_entries ORDER BY id DESC LIMIT :l"),
                {"l": max(1, limit)},
            ).all()
        finally:
            db.close()
        return [{"ts": r[0], "level": r[1], "logger": r[2], "message": r[3]} for r in rows]


_backend_handler = BackendLogHandler()


def attach_backend_handler() -> None:
    """Attach the persistent store handler to the root logger exactly once."""
    root = logging.getLogger()
    if not any(isinstance(h, BackendLogHandler) for h in root.handlers):
        root.addHandler(_backend_handler)


def backend_logs(limit: int = 100, level: str | None = None, logger: str | None = None, q: str | None = None) -> list[dict]:
    """MOD-374: newest first, filtered server-side, then bounded to limit."""
    entries = _backend_handler.entries(limit=MAX_LIMIT)  # newest first
    filtered = [e for e in entries if _entry_matches(e, level, logger, q)]
    return filtered[: min(max(1, limit), MAX_LIMIT)]


_lock = threading.Lock()


def record_daemon_logs(device_id: int, entries: list) -> int:
    """Store daemon log entries for a device, deduplicated by (boot_id, seq) via
    the UNIQUE constraint (E1: persistent across restarts). Returns the highest
    seq stored (the log_ack for the daemon)."""
    max_seq = 0
    db = _session()
    try:
        with _lock:
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                seq = entry.get("seq")
                db.execute(
                    text(
                        "INSERT OR IGNORE INTO daemon_log_entries (device_id, boot_id, seq, ts, ts_epoch, level, logger, message) "
                        "VALUES (:d,:b,:s,:ts,:e,:lvl,:lg,:msg)"
                    ),
                    {
                        "d": device_id,
                        "b": entry.get("boot_id"),
                        "s": seq,
                        "ts": entry.get("ts"),
                        "e": _ts_epoch(entry.get("ts")),
                        "lvl": entry.get("level"),
                        "lg": entry.get("logger"),
                        "msg": entry.get("message"),
                    },
                )
                if isinstance(seq, int):
                    max_seq = max(max_seq, seq)
            _purge_expired(db)
            db.commit()
    finally:
        db.close()
    return max_seq


def daemon_logs(limit: int = 100, level: str | None = None, logger: str | None = None, q: str | None = None, device_id: int | None = None) -> list[dict]:
    """All stored daemon log entries across devices, newest first, filtered
    server-side (MOD-374), then bounded."""
    db = _session()
    try:
        rows = db.execute(
            text("SELECT device_id, boot_id, seq, ts, level, logger, message FROM daemon_log_entries ORDER BY ts_epoch DESC, id DESC")
        ).all()
    finally:
        db.close()
    all_entries = [
        {"device_id": r[0], "boot_id": r[1], "seq": r[2], "ts": r[3], "level": r[4], "logger": r[5], "message": r[6]}
        for r in rows
    ]
    filtered = [e for e in all_entries if _entry_matches(e, level, logger, q, device_id)]
    return filtered[: min(max(1, limit), MAX_LIMIT)]


def reset() -> None:
    """Test helper: clear all persisted log state."""
    db = _session()
    try:
        with _lock:
            db.execute(text("DELETE FROM backend_log_entries"))
            db.execute(text("DELETE FROM daemon_log_entries"))
            db.commit()
    finally:
        db.close()


def clear_backend_logs() -> int:
    """D-451: delete ALL backend log entries (admin action "Leeren"). Returns the count."""
    db = _session()
    try:
        with _lock:
            result = db.execute(text("DELETE FROM backend_log_entries"))
            db.commit()
            return result.rowcount or 0
    finally:
        db.close()


def clear_daemon_logs() -> int:
    """D-451: delete ALL daemon log entries (admin action "Leeren"). Returns the count."""
    db = _session()
    try:
        with _lock:
            result = db.execute(text("DELETE FROM daemon_log_entries"))
            db.commit()
            return result.rowcount or 0
    finally:
        db.close()
