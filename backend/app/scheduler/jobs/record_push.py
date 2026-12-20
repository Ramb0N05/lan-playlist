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


_waveform_trigger_enabled = True


def maybe_schedule_waveform_fetch(spotify_track_id: str | None) -> bool:
    """D-453: after the first PlayHistory row of a song, start a non-blocking background
    waveform fetch (asyncio task with its own DB session). No-op when disabled or when
    there is no running event loop (sync test contexts). D-470: the audio-analysis
    fetch only exists in waveform_source mode "api" (in "daemon" mode the waveform is
    recorded via loopback, in "off" there is no waveform at all)."""
    if not _waveform_trigger_enabled or not spotify_track_id:
        return False
    from ...config import get_settings

    if get_settings().waveform_source != "api":
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    loop.create_task(_waveform_fetch_task(spotify_track_id))
    return True


async def _waveform_fetch_task(spotify_track_id: str) -> None:
    """D-453/D-469 background task: own DB session, waveform fetch+store. The token comes
    with a fallback (first "playback", then "admin" like the other scheduler jobs) so the
    fetch really runs when the trigger fires; when neither account has a usable token the
    skip is logged at INFO with the context. Every real attempt goes through the normal
    _request pipeline (metrics family audio_analysis + backend log). All exceptions are
    caught and logged - never a crash, never blocking."""
    from ...db import get_session_factory
    from ...services import waveform as waveform_svc
    from ...services.playback import get_valid_token
    from ...spotify.client import SpotifyClient

    db = get_session_factory()()
    try:
        client = SpotifyClient()
        token = await get_valid_token(db, "playback", client)
        if not token:
            token = await get_valid_token(db, "admin", client)
        if not token:
            logger.info(
                "waveform fetch skipped for %s: neither the playback nor the admin account has a usable access token",
                spotify_track_id,
            )
            return
        await waveform_svc.fetch_and_store_waveform(db, client, spotify_track_id, token)
        db.commit()
    except Exception:
        logger.exception("waveform background fetch failed for %s", spotify_track_id)
    finally:
        db.close()


_record_push_lock = threading.Lock()


_main_loop: asyncio.AbstractEventLoop | None = None


def set_main_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    global _main_loop
    _main_loop = loop


def main_loop() -> asyncio.AbstractEventLoop | None:
    """D-567: the captured main loop (None before the lifespan ran)."""
    return _main_loop


def main_loop_running() -> bool:
    """D-567: True when the main uvicorn loop is captured AND running - background
    work spawned from worker threads can then be scheduled on it fire-and-forget."""
    return _main_loop is not None and _main_loop.is_running()


_RUN_BG_MAIN_LOOP_WAIT_SEC = 600


def _run_bg(coro_factory) -> None:
    """D-517: run coro_factory(fresh_client: bool) loop-safely. With a running main
    loop the coroutine is scheduled on it and shares its clients (fresh_client=False);
    otherwise it runs in a fresh asyncio.run loop and must use its own per-call client
    created and closed inside that same loop (fresh_client=True, async with). An
    httpx.AsyncClient is bound to the loop it was created on - cross-loop use of a
    shared client fails with "RuntimeError: Event loop is closed".
    D-530: the calling thread waits for completion on the main loop, but NOT with a
    fixed 30 s timeout against a loop that the playlist sync used to block for minutes
    (TimeoutError in the log) - the wait has a large safety bound and a timeout only
    logs a warning."""
    if _main_loop is not None and _main_loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(coro_factory(False), _main_loop).result(timeout=_RUN_BG_MAIN_LOOP_WAIT_SEC)
        except concurrent.futures.TimeoutError:
            logger.warning("background job on the main loop did not finish within %ss", _RUN_BG_MAIN_LOOP_WAIT_SEC)
    else:
        asyncio.run(coro_factory(True))


def request_waveform_record_push(device_id: int, args: dict) -> bool:
    """D-516: fire-and-forget push of a waveform_record command to the daemon listener
    (MOD-357 pattern): the backend detected a play start with a recording-needed
    waveform and pushes the request actively per /command instead of waiting for the
    next heartbeat beat. Non-blocking for the heartbeat handler: own DB session in a
    background thread, in-flight guarded. The heartbeat field waveform_record_requested
    stays as refresh/fallback, the ack semantics (waveform_ack) are unchanged.
    D-517: loop-safe - on the main loop the shared daemon client is used, without a
    main loop a per-call client lives and dies inside the job's own asyncio.run loop."""
    if not _record_push_lock.acquire(blocking=False):
        return False

    def _run() -> None:
        try:
            from ...db import get_session_factory
            from ...services.playback import daemon_action

            async def _push(fresh_client: bool) -> None:
                db = get_session_factory()()
                try:
                    if fresh_client:
                        # D-517: no running main loop -> own client in this very loop
                        import httpx

                        async with httpx.AsyncClient(timeout=10.0) as http:
                            await daemon_action(db, device_id, "waveform_record", None, args, client=http)
                    else:
                        # main loop: the persistent shared daemon client lives on it
                        await daemon_action(db, device_id, "waveform_record", None, args)
                finally:
                    db.close()

            _run_bg(_push)
        except Exception:
            logger.exception("waveform_record push to device %s failed", device_id)
        finally:
            _record_push_lock.release()

    threading.Thread(target=_run, daemon=True, name="waveform-record-push").start()
    return True

