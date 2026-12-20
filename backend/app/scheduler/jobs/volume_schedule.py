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

async def apply_scheduled_volume(db: Session, spotify_client=None, now: datetime | None = None) -> dict | None:
    """Volume schedule job: applies the interpolated schedule value of the active
    event when its volume mode is "schedule" and the value changed since the last
    application (logic lives in services.volume; the job runs every second so
    minute-resolution curve points take effect within 1 s)."""
    from ...services import volume as volume_svc

    return await volume_svc.apply_scheduled_volume(db, spotify_client, now)

