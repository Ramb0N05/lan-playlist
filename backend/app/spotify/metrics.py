"""WP-5 (D-083): recording of real Spotify Web API network calls.

record_call(family, outcome) upserts one ApiCallCounter row (day/minute in the
active event's timezone, UTC fallback) using its own short-lived session from
get_session_factory. Write errors are only logged and never affect the API
call; tests can monkeypatch record_call.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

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


def record_call(family: str, outcome: str) -> None:
    """Upsert count + 1 for (day, minute, family, outcome); never raises.

    MOD-401 (D-091): a single atomic SQLite upsert (INSERT ... ON CONFLICT DO UPDATE)
    instead of SELECT-then-INSERT - two parallel calls in the same minute bucket used
    to both miss the SELECT and violate the primary key on the second INSERT
    (sqlite3.IntegrityError: UNIQUE constraint failed: api_call_counters.day, ...).
    """
    try:
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        from ..db import get_session_factory
        from ..models import ApiCallCounter

        factory = get_session_factory()
        db = factory()
        try:
            tz = _active_event_timezone(db)
            now = datetime.now(tz)
            day = now.strftime("%Y-%m-%d")
            minute = now.hour * 60 + now.minute
            stmt = sqlite_insert(ApiCallCounter).values(
                day=day, minute=minute, family=family, outcome=outcome, count=1
            ).on_conflict_do_update(
                index_elements=[ApiCallCounter.day, ApiCallCounter.minute, ApiCallCounter.family, ApiCallCounter.outcome],
                set_={"count": ApiCallCounter.__table__.c.count + 1},
            )
            db.execute(stmt)
            db.commit()
        finally:
            db.close()
    except Exception:
        logger.warning("record_call failed (family=%s outcome=%s)", family, outcome, exc_info=True)
