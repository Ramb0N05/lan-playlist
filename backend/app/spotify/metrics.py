"""WP-5 (D-083): recording of real Spotify Web API network calls.

record_call(family, outcome) upserts one ApiCallCounter row (day/minute in the
active event's timezone, UTC fallback). The timezone is read on its own short
read-only session and the upsert runs on a connection that starts with
BEGIN IMMEDIATE (B7), so a parallel writer can never hit the SQLite
deferred-read-then-write-upgrade deadlock ("database is locked"). Write
errors are only logged and never affect the API call; tests can monkeypatch
record_call.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# B7: bounded retry on "database is locked" - max 3 attempts, 50/100 ms backoff
LOCK_RETRY_ATTEMPTS = 3
LOCK_RETRY_BACKOFF_SEC = 0.05

OUTCOME_OK = "ok"
OUTCOME_RATE_LIMITED = "rate_limited"
OUTCOME_QUOTA_EXCEEDED = "quota_exceeded"
OUTCOME_ERROR = "error"


def _active_event_timezone(db) -> ZoneInfo | timezone:
    """Timezone of the active event; UTC when no active event exists."""
    from sqlalchemy import select

    from ..models import Event

    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    if event is not None and event.timezone:
        try:
            return ZoneInfo(event.timezone)
        except Exception:
            logger.warning("unknown event timezone %r, falling back to UTC", event.timezone)
    return timezone.utc


def _active_event_timezone_readonly() -> ZoneInfo | timezone:
    """B7: read the event timezone on its own short-lived read-only session - never on
    the same connection as the counter upsert (a deferred read-then-write upgrade on one
    connection is what produced the immediate SQLITE_BUSY 'database is locked')."""
    from ..db import get_session_factory

    factory = get_session_factory()
    db = factory()
    try:
        return _active_event_timezone(db)
    finally:
        db.close()


def _upsert_counter(day: str, minute: int, family: str, outcome: str) -> None:
    """B7: single atomic upsert on a connection that begins with BEGIN IMMEDIATE, so
    the write lock is taken up front and the connect timeout (30 s) applies instead of
    an immediate SQLITE_BUSY on a lock upgrade."""
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    from ..db import get_engine, get_session_factory
    from ..models import ApiCallCounter

    factory = get_session_factory()
    engine = factory.kw.get("bind") if factory.kw.get("bind") is not None else get_engine()
    stmt = sqlite_insert(ApiCallCounter).values(
        day=day, minute=minute, family=family, outcome=outcome, count=1
    ).on_conflict_do_update(
        index_elements=[ApiCallCounter.day, ApiCallCounter.minute, ApiCallCounter.family, ApiCallCounter.outcome],
        set_={"count": ApiCallCounter.__table__.c.count + 1},
    )
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        conn.execute(stmt)
        conn.commit()


def record_call(family: str, outcome: str) -> None:
    """Upsert count + 1 for (day, minute, family, outcome); never raises.

    MOD-401 (D-091): a single atomic SQLite upsert (INSERT ... ON CONFLICT DO UPDATE)
    instead of SELECT-then-INSERT - two parallel calls in the same minute bucket used
    to both miss the SELECT and violate the primary key on the second INSERT
    (sqlite3.IntegrityError: UNIQUE constraint failed: api_call_counters.day, ...).

    B7: the upsert runs in a BEGIN IMMEDIATE transaction on a fresh connection (the
    timezone is read separately) and is retried at most LOCK_RETRY_ATTEMPTS times with
    a short backoff on OperationalError "database is locked"; afterwards only a warning
    is logged - the contract "never raises" is unchanged.
    """
    try:
        from sqlalchemy.exc import OperationalError

        tz = _active_event_timezone_readonly()
        now = datetime.now(tz)
        day = now.strftime("%Y-%m-%d")
        minute = now.hour * 60 + now.minute
        last_exc: Exception | None = None
        for attempt in range(LOCK_RETRY_ATTEMPTS):
            try:
                _upsert_counter(day, minute, family, outcome)
                return
            except OperationalError as exc:
                if "database is locked" not in str(exc):
                    raise
                last_exc = exc
                if attempt + 1 < LOCK_RETRY_ATTEMPTS:
                    time.sleep(LOCK_RETRY_BACKOFF_SEC * (attempt + 1))  # 50 ms, then 100 ms
        raise last_exc  # type: ignore[misc]
    except Exception:
        logger.warning("record_call failed (family=%s outcome=%s)", family, outcome, exc_info=True)
