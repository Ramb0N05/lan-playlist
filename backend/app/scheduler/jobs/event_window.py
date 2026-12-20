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

from .resets import *  # sibling (split module)
from .resets import _get_setting  # sibling private name (split module)
from .resets import _set_setting  # sibling private name (split module)
from .resets import _clear_sync_pending_commit  # sibling private name (split module)
from .resets import _initial_sync_done_commit  # sibling private name (split module)

def finish_elapsed_events(db: Session, now: datetime | None = None) -> list[int]:
    """Move active events past end_ts to finished (ANF-004). Returns finished event ids."""
    now = now or datetime.now(timezone.utc)
    finished: list[int] = []
    active = db.execute(select(Event).where(Event.status == "active")).scalars().all()
    for event in active:
        if parse_iso(event.end_ts) <= now:
            event.status = "finished"
            audit.log_action(db, "event_status_change", {"event_id": event.id, "to": "finished"}, actor_user_id=None)
            finished.append(event.id)
    db.commit()
    return finished

