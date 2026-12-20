"""Scheduler jobs (section 4): sunrise resets, event window, watchdog, session cleanup.

All jobs are plain functions taking an explicit `now` so tests can run them
with a mocked clock (step 10 simulation: scheduler resets with mocked time).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...models import (
    AppSetting,
    Event,
    EventConfig,
    PlayHistory,
    PlaybackDevice,
    Song,
    SpotifyAccount,
    SunriseTime,
)
from ...services import audit, budget, reset_time
from ...spotify.client import QuotaActiveError, QuotaExceededError, ThrottleActiveError
from ...timeutil import parse_iso, to_iso, utcnow_iso

logger = logging.getLogger(__name__)


SUNRISE_HORIZON_DAYS = 14  # legacy constant, kept for compatibility; unused since block 12


RESET_RECALC_INTERVAL_SEC = 6 * 3600


def _get_setting(db: Session, key: str) -> str | None:
    row = db.get(AppSetting, key)
    return row.value if row else None


def _set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value=value)
        db.add(row)
    else:
        row.value = value


async def ensure_sunrise_times(db: Session, event: Event, now: datetime | None = None) -> list[SunriseTime]:
    """Compute and store the reset times of the current and the next event day (ANF-012,
    block 12: day-current instead of a 14-day horizon, recalculated at most every 6 h).

    The reset mode comes from EventConfig.sunrise_source (sunrise/mars/kad_sun/kad_mars/
    fixed); the computation itself lives in services.reset_time (Skyfield + open-meteo,
    mocked in tests). A day whose reset cannot be computed (TIME FROZEN) gets no row, so
    apply_due_resets leaves that day running."""
    from zoneinfo import ZoneInfo

    now = now or datetime.now(timezone.utc)
    last_calc = _get_setting(db, f"reset_times_computed_at_{event.id}")
    if last_calc is not None and (now - parse_iso(last_calc)).total_seconds() < RESET_RECALC_INTERVAL_SEC:
        return []
    config = db.get(EventConfig, event.id)
    tz = ZoneInfo(event.timezone)
    start_local = parse_iso(event.start_ts).astimezone(tz)
    applied = int(_get_setting(db, f"sunrise_applied_{event.id}") or 0)
    created: list[SunriseTime] = []
    for day_index in (max(1, applied + 1), applied + 2):
        local_day = (start_local + timedelta(days=day_index - 1)).date()
        result = await reset_time.compute_reset_utc(event, config, local_day, db)
        if result is None:
            continue  # TIME FROZEN: no row for this day
        reset_ts, source_used = result
        existing = db.execute(
            select(SunriseTime).where(SunriseTime.event_id == event.id, SunriseTime.day_index == day_index)
        ).scalar_one_or_none()
        if existing is None:
            row = SunriseTime(event_id=event.id, day_index=day_index, sunrise_ts=to_iso(reset_ts), source=source_used)
            db.add(row)
            created.append(row)
        else:
            existing.sunrise_ts = to_iso(reset_ts)
            existing.source = source_used
    _set_setting(db, f"reset_times_computed_at_{event.id}", to_iso(now))
    db.flush()
    return created


async def apply_due_resets(db: Session, spotify_client=None, now: datetime | None = None) -> list[int]:
    """Apply sunrise resets whose time has passed (ANF-012, ANF-015). Returns applied day indexes.

    MOD-399 (D-089): after a due reset of an event with auto_shuffle=1 the playlist is
    shuffled exactly once per applied day via shuffle_playlist (admin token like the watchdog).
    D-567: the synchronous DB phase runs via run_in_threadpool, never inline on the
    event loop; only the Spotify auto-shuffle calls stay on the loop."""
    now = now or datetime.now(timezone.utc)

    def _sync_phase() -> tuple[list[int], list[Event]]:
        applied: list[int] = []
        shuffle_events: list[Event] = []
        active = db.execute(select(Event).where(Event.status == "active")).scalars().all()
        for event in active:
            config = db.get(EventConfig, event.id)
            last_applied = int(_get_setting(db, f"sunrise_applied_{event.id}") or 0)
            due = db.execute(
                select(SunriseTime)
                .where(SunriseTime.event_id == event.id, SunriseTime.day_index > last_applied)
                .order_by(SunriseTime.day_index)
            ).scalars().all()
            event_applied: list[int] = []
            for row in due:
                if parse_iso(row.sunrise_ts) <= now:
                    budget.apply_reset(db, event, config, row)
                    last_applied = row.day_index
                    applied.append(row.day_index)
                    event_applied.append(row.day_index)
                    audit.log_action(db, "config_change", {"reset_day_index": row.day_index, "source": row.source, "key": f"sunrise_applied_{event.id}", "old_value": None, "new_value": row.day_index}, actor_user_id=None)  # MOD-140
            _set_setting(db, f"sunrise_applied_{event.id}", str(last_applied))
            if event_applied and config is not None and config.auto_shuffle == 1:
                shuffle_events.append(event)
        db.commit()
        return applied, shuffle_events

    applied, shuffle_events = await run_in_threadpool(_sync_phase)
    for event in shuffle_events:
        # auto-shuffle exactly once per applied (due) day
        try:
            from ...services.playback import get_valid_token
            from ...services.playlist import shuffle_playlist

            if spotify_client is None:
                from ...spotify.client import SpotifyClient

                spotify_client = SpotifyClient()
            admin_token = await get_valid_token(db, "admin", spotify_client)
            if admin_token:
                await shuffle_playlist(db, spotify_client, event, admin_token, None)
        except Exception:
            logger.exception("auto-shuffle after reset failed for event %s", event.id)
    return applied


def _clear_sync_pending_commit(db: Session, event_id: int) -> None:
    """D-567: clear the sync-pending marker + commit (sync DB write - callers run it
    via run_in_threadpool so the event loop is never blocked by it)."""
    from ...services.playlist import _clear_sync_pending

    _clear_sync_pending(db, event_id)
    db.commit()


def _initial_sync_done_commit(db: Session, event_id: int) -> None:
    """D-567: mark the initial sync done + commit (sync DB write - callers run it via
    run_in_threadpool so the event loop is never blocked by it)."""
    from ...services.playlist import _set_initial_sync_done

    _set_initial_sync_done(db, event_id)
    db.commit()

