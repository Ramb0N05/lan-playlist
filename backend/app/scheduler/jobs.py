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

from ..models import (
    AppSetting,
    Event,
    EventConfig,
    PlayHistory,
    PlaybackDevice,
    Song,
    SpotifyAccount,
    SunriseTime,
)
from ..services import audit, budget, reset_time
from ..spotify.client import QuotaActiveError, QuotaExceededError, ThrottleActiveError
from ..timeutil import parse_iso, to_iso, utcnow_iso

logger = logging.getLogger(__name__)

SUNRISE_HORIZON_DAYS = 14  # legacy constant, kept for compatibility; unused since block 12
# block 12: reset times are computed day-current and recalculated at most every 6 h
RESET_RECALC_INTERVAL_SEC = 6 * 3600

# MOD-357: in-flight guard for heartbeat-triggered immediate watchdog ticks
# (analog to the scheduler's max_instances/coalesce: no tick piles up)
_watchdog_trigger_lock = threading.Lock()
# tests disable the background thread via this flag or WATCHDOG_IMMEDIATE_TRIGGER=0
# (S-03: no real Spotify call)
_watchdog_trigger_enabled = os.environ.get("WATCHDOG_IMMEDIATE_TRIGGER", "1") not in ("0", "false", "no")

# C5: in-flight guard + enable flag for heartbeat-triggered immediate shuffle
# auto-disable (same non-blocking background pattern as MOD-357)
_shuffle_disable_lock = threading.Lock()
_shuffle_disable_enabled = True
# C5: when shuffle stays true (disable failed), retry at most once per 30 s
SHUFFLE_DISABLE_RETRY_SEC = 30

# D-453: tests disable the waveform background trigger via this flag (S-03: no real Spotify call)
_waveform_trigger_enabled = True

# D-468: desync B via expected-next-track, in-memory (process-global, keyed by event_id).
# On every watchdog tick with a known current song the track id of the expected next song
# is stored (position + 1, wrap to position 1; without a current song: position 1); on an
# observed track change the new track id is compared against the stored expectation.
_desync_b_expected: dict[int, dict] = {}  # event_id -> {"track_id": str, "position": int}
_desync_b_prev_track: dict[int, str | None] = {}  # event_id -> track id seen on the previous tick


def _desync_b_reset(event_id: int) -> None:
    """D-468: drop the stored expectation - after shuffles and syncs the new song positions
    are transmitted first, then the expectation is rebuilt from them and checked again."""
    _desync_b_expected.pop(event_id, None)
    _desync_b_prev_track.pop(event_id, None)


def _expected_next_track(db: Session, event_id: int, current_position: int | None) -> dict | None:
    """D-468: the track id expected at the next song change - the song at position + 1
    (wrap: the last position expects position 1); without a current song: position 1."""
    songs = db.execute(
        select(Song).where(Song.event_id == event_id).order_by(Song.position_in_playlist, Song.id)
    ).scalars().all()
    if not songs:
        return None
    by_pos = {s.position_in_playlist: s for s in songs}
    n_max = max(by_pos)
    if current_position is None:
        nxt = by_pos.get(1)
    else:
        nxt = by_pos.get(current_position + 1 if current_position < n_max else 1)
    if nxt is None:
        return None
    return {"track_id": nxt.spotify_track_id, "position": nxt.position_in_playlist}


def maybe_schedule_waveform_fetch(spotify_track_id: str | None) -> bool:
    """D-453: after the first PlayHistory row of a song, start a non-blocking background
    waveform fetch (asyncio task with its own DB session). No-op when disabled or when
    there is no running event loop (sync test contexts). D-470: the audio-analysis
    fetch only exists in waveform_source mode "api" (in "daemon" mode the waveform is
    recorded via loopback, in "off" there is no waveform at all)."""
    if not _waveform_trigger_enabled or not spotify_track_id:
        return False
    from ..config import get_settings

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
    from ..db import get_session_factory
    from ..services import waveform as waveform_svc
    from ..services.playback import get_valid_token
    from ..spotify.client import SpotifyClient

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


def request_watchdog_tick() -> bool:
    """MOD-357: schedule a watchdog tick in the background (song change reported by a
    daemon heartbeat). Non-blocking: returns False when disabled or when a tick is
    already in flight. The tick runs with its own DB session in a daemon thread, so
    the heartbeat path never blocks; watchdog_last stays consistent because only
    one triggered tick can run at a time."""
    if not _watchdog_trigger_enabled:
        return False
    if not _watchdog_trigger_lock.acquire(blocking=False):
        return False

    def _run() -> None:
        try:
            from ..db import get_session_factory
            from ..spotify.client import SpotifyClient

            async def _tick(fresh_client: bool) -> None:
                # D-517: the SpotifyClient is created inside the coroutine, so its
                # lazily created httpx client binds to whichever loop runs this -
                # safe on the main loop and in a fresh asyncio.run loop alike
                db = get_session_factory()()
                try:
                    await watchdog_tick(db, SpotifyClient())
                finally:
                    db.close()

            _run_bg(_tick)
        except Exception:
            logger.exception("immediate watchdog tick failed")
        finally:
            _watchdog_trigger_lock.release()

    threading.Thread(target=_run, daemon=True, name="watchdog-immediate").start()
    return True


def shuffle_disable_due(db: Session, now: datetime | None = None) -> bool:
    """C5: the heartbeat path asks this before spawning the background disable - the
    global auto_disable_shuffle flag must be on and at least SHUFFLE_DISABLE_RETRY_SEC
    must have passed since the last attempt (no spam on repeated shuffle=true beats)."""
    if (_get_setting(db, "auto_disable_shuffle") or "0") != "1":
        return False
    last = _get_setting(db, "last_shuffle_disable_attempt")
    if last is None:
        return True
    now = now or datetime.now(timezone.utc)
    return (now - parse_iso(last)).total_seconds() >= SHUFFLE_DISABLE_RETRY_SEC


def _shuffle_disable_foreign_gate(db: Session) -> bool:
    """D-459: True when the current deviation is a foreign playlist - the stored
    watchdog snapshot's foreign_context flag or the shared classification of the
    snapshot (DB-only, no Spotify call)."""
    from ..services.playback import compute_queue_state

    wd = _watchdog_snapshot(db)
    if wd.get("foreign_context"):
        return True
    pseudo = {"track_id": wd.get("current_track"), "title": wd.get("current_title"), "artist": wd.get("current_artist")}
    return compute_queue_state(db, pseudo, wd) == "foreign_playlist"


_record_push_lock = threading.Lock()

# D-517: the main (uvicorn) event loop, captured in the FastAPI lifespan via
# set_main_loop(). Background jobs spawned from worker threads are scheduled on it
# with run_coroutine_threadsafe, so module-global async clients (the persistent daemon
# httpx client) are only ever used on the loop they were created on. Without a running
# main loop (tests) each job runs in its own asyncio.run loop with a per-call client.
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


# D-530: safety bound for waiting on a background job scheduled on the main loop.
# The playlist sync no longer blocks the main loop (its DB reconcile runs in one
# short write transaction without awaits, the network pagination yields), so a
# watchdog tick running during a sync completes immediately - the old fixed 30 s
# timeout fired exactly then and surfaced as TimeoutError. The bound is only a
# backstop against a dead/stuck loop and logs a warning instead of raising.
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
            from ..db import get_session_factory
            from ..services.playback import daemon_action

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


def request_shuffle_disable() -> bool:
    """C5: run the shuffle auto-disable in the background (own DB session, in-flight
    guarded), so the heartbeat response never blocks. The global flag + the 30 s
    throttle are re-checked inside with the fresh session."""
    if not _shuffle_disable_enabled:
        return False
    if not _shuffle_disable_lock.acquire(blocking=False):
        return False

    def _run() -> None:
        try:
            from ..db import get_session_factory
            from ..spotify.client import SpotifyClient

            async def _go(fresh_client: bool) -> None:
                # D-517: like the watchdog tick - the client binds to the running loop
                db = get_session_factory()()
                try:
                    now = datetime.now(timezone.utc)
                    if not shuffle_disable_due(db, now):
                        return
                    # D-459 shuffle gate (heartbeat path, DB-only): never disable shuffle
                    # while the current deviation is a foreign playlist
                    if _shuffle_disable_foreign_gate(db):
                        return
                    from ..services.playback import get_valid_token

                    client = SpotifyClient()
                    token = await get_valid_token(db, "playback", client)
                    await disable_active_shuffle(db, client, token, now)
                    _set_setting(db, "last_shuffle_disable_attempt", to_iso(now))
                    db.commit()
                finally:
                    db.close()

            _run_bg(_go)
        except Exception:
            logger.exception("immediate shuffle auto-disable failed")
        finally:
            _shuffle_disable_lock.release()

    threading.Thread(target=_run, daemon=True, name="shuffle-immediate").start()
    return True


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
            from ..services.playback import get_valid_token
            from ..services.playlist import shuffle_playlist

            if spotify_client is None:
                from ..spotify.client import SpotifyClient

                spotify_client = SpotifyClient()
            admin_token = await get_valid_token(db, "admin", spotify_client)
            if admin_token:
                await shuffle_playlist(db, spotify_client, event, admin_token, None)
        except Exception:
            logger.exception("auto-shuffle after reset failed for event %s", event.id)
    return applied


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


async def apply_scheduled_volume(db: Session, spotify_client=None, now: datetime | None = None) -> dict | None:
    """Volume schedule job: applies the interpolated schedule value of the active
    event when its volume mode is "schedule" and the value changed since the last
    application (logic lives in services.volume; the job runs every second so
    minute-resolution curve points take effect within 1 s)."""
    from ..services import volume as volume_svc

    return await volume_svc.apply_scheduled_volume(db, spotify_client, now)


def _fresh_daemon_playback(db: Session, now: datetime) -> dict | None:
    """D-101/D-103: the daemon's playback dict from the stored report, but only
    when a title is present and the report is still fresh (same threshold as the
    monitoring merge). DB-only, never calls Spotify."""
    from ..services.playback import daemon_freshness_threshold_sec

    device = db.execute(select(PlaybackDevice)).scalars().first()
    if device is None or not device.last_seen or not device.last_report_json:
        return None
    try:
        report = json.loads(device.last_report_json)
    except Exception:
        return None
    playback = report.get("playback") or {}
    if not playback.get("title"):
        return None
    age = (now - parse_iso(device.last_seen)).total_seconds()
    if age > daemon_freshness_threshold_sec():
        return None
    return playback


def _watchdog_snapshot(db: Session) -> dict:
    """The stored watchdog_last snapshot (previous tick), empty dict when absent."""
    row = db.get(AppSetting, "watchdog_last")
    if row is None:
        return {}
    try:
        data = json.loads(row.value)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _raw_queue_state(db: Session, state: dict | None, watchdog: dict | None) -> str:
    """D-459: classify the raw Web API playback state with the shared
    compute_queue_state (adapted to the raw data: track id/title/artist from
    state.item, context from state.context or the watchdog snapshot)."""
    from ..services.playback import compute_queue_state

    item = (state or {}).get("item") or {}
    artists = ", ".join(a.get("name", "") for a in item.get("artists") or [])
    pseudo = {"track_id": item.get("id"), "title": item.get("name"), "artist": artists}
    wd = dict(watchdog or {})
    if not wd.get("context_uri"):
        wd["context_uri"] = ((state or {}).get("context") or {}).get("uri")
    return compute_queue_state(db, pseudo, wd)


async def _evaluate_playlist_sync(db: Session, spotify_client, event: Event, admin_token: str, state: dict | None, daemon_playback: dict | None, now: datetime) -> list[dict]:
    """D-101/D-468: event-driven playlist sync decision for one watchdog tick. First
    match wins, decided purely from DB + the already-fetched playback state:
      1. shuffle_pending marker -> resume_pending_shuffle; afterwards case 2 runs
         once when its flag is also set. Desync-B recognition is suspended until the
         new positions are transmitted, then rebuilt (D-468).
      2. playlist_sync_pending_{event_id} == "1" (set by every successful write)
         -> one full reconcile, store snapshot + meta, clear the flag; same suspension.
      3. event has no Song rows -> initial sync.
      4. desync A: context is the event playlist and the playing track id has no
         Song row -> full reconcile.
      5. desync B (D-468): a known track plays in the event playlist context; on an
         observed track change the new track id differs from the stored expected-next
         track id, the song is playing and shuffle is inactive (Web API shuffle_state
         == false and fresh daemon shuffle is not true) -> full reconcile, at most
         once per hour per event.
    Otherwise this tick makes zero playlists-family calls.
    E7: returns warning entries for detected desyncs A and B (codes
    playlist_desync_a / playlist_desync_b)."""
    from ..services.playlist import (
        _clear_sync_pending,
        _get_initial_sync_done,
        _get_shuffle_marker,
        _get_sync_pending,
        _set_initial_sync_done,
        resume_pending_shuffle,
        sync_event_playlist,
    )

    warnings: list[dict] = []
    marker = _get_shuffle_marker(db, event.id)
    if marker is not None:
        await resume_pending_shuffle(db, spotify_client, event, admin_token)
        if _get_sync_pending(db, event.id):
            await sync_event_playlist(db, spotify_client, event, admin_token)
            await run_in_threadpool(_clear_sync_pending_commit, db, event.id)
        _desync_b_reset(event.id)  # D-468: rebuild the expectation from the new positions
        return warnings
    if _get_sync_pending(db, event.id):
        await sync_event_playlist(db, spotify_client, event, admin_token)
        await run_in_threadpool(_clear_sync_pending_commit, db, event.id)
        _desync_b_reset(event.id)  # D-468: positions retransmitted -> rebuild expectation
        return warnings
    song_count = db.execute(select(func.count(Song.id)).where(Song.event_id == event.id)).scalar_one()
    if song_count == 0:
        if not _get_initial_sync_done(db, event.id):
            await sync_event_playlist(db, spotify_client, event, admin_token)  # initial sync, once per event
            await run_in_threadpool(_initial_sync_done_commit, db, event.id)
        _desync_b_reset(event.id)
        return warnings
    state = state or {}
    context = state.get("context") or {}
    context_uri = context.get("uri")
    playlist_uri = f"spotify:playlist:{event.active_playlist_id}"
    current = state.get("item") or {}
    track_id = current.get("id")
    if context_uri == playlist_uri:
        if not track_id:
            # D-468: no current song -> the expected next track is the one at position 1
            _desync_b_prev_track[event.id] = None
            nxt = _expected_next_track(db, event.id, None)
            if nxt is not None:
                _desync_b_expected[event.id] = nxt
            return warnings
        known = db.execute(
            select(Song.id).where(Song.event_id == event.id, Song.spotify_track_id == track_id)
        ).first() is not None
        if not known:
            # D-459 auto-sync gate: classify the current state first - a manual queue
            # (or a foreign playlist) must never be auto-synced away
            queue_state = _raw_queue_state(db, state, _watchdog_snapshot(db))
            if queue_state == "manual_queue":
                warnings.append({"code": "playlist_desync_a", "message": "Playlist-Desync A: laufender Song nicht in der Veranstaltungs-Playlist – Auto-Sync unterdrückt: manuelle Warteschlange erkannt"})
                return warnings
            if queue_state == "foreign_playlist":
                return warnings  # wrong_context warning already added by watchdog_tick
            # E7: desync A is always surfaced as a monitoring warning
            warnings.append({"code": "playlist_desync_a", "message": "Playlist-Desync A: laufender Song nicht in der Veranstaltungs-Playlist – Auto-Sync läuft"})
            await sync_event_playlist(db, spotify_client, event, admin_token)  # desync A
            _desync_b_reset(event.id)  # positions changed by the sync -> rebuild expectation
            return warnings
        # desync B (D-468): track-change vs the stored expected-next track id
        song = db.execute(
            select(Song).where(Song.event_id == event.id, Song.spotify_track_id == track_id)
        ).scalar_one_or_none()
        if song is not None:
            prev = _desync_b_prev_track.get(event.id)
            expected = _desync_b_expected.get(event.id)
            changed = prev is not None and prev != track_id
            web_shuffle = state.get("shuffle_state")
            daemon_shuffle = (daemon_playback or {}).get("shuffle")
            shuffle_active = web_shuffle is not False or daemon_shuffle is True
            desync = bool(
                changed
                and expected is not None
                and track_id != expected["track_id"]
                and state.get("is_playing")
                and not shuffle_active
            )
            if desync:
                base = f"Playlist-Desync B: Song an Position {song.position_in_playlist} gespielt, erwartet Position {expected['position']}"
                # D-459 auto-sync gate (same classification as desync A)
                queue_state = _raw_queue_state(db, state, _watchdog_snapshot(db))
                if queue_state == "manual_queue":
                    warnings.append({"code": "playlist_desync_b", "message": f"{base} – Auto-Sync unterdrückt: manuelle Warteschlange erkannt"})
                elif queue_state == "foreign_playlist":
                    pass  # no auto-sync; wrong_context warning already present
                else:
                    last = _get_setting(db, f"last_desync_sync_{event.id}")
                    cooldown_active = last is not None and (now - parse_iso(last)).total_seconds() < 3600
                    if not cooldown_active:
                        _set_setting(db, f"last_desync_sync_{event.id}", to_iso(now))
                        db.commit()
                        warnings.append({"code": "playlist_desync_b", "message": f"{base} – Auto-Sync läuft"})
                        await sync_event_playlist(db, spotify_client, event, admin_token)  # at most once per hour
                        _desync_b_reset(event.id)
                    else:
                        # D-459: desync warning carries the expected next auto-sync time (event timezone, de-DE)
                        from zoneinfo import ZoneInfo

                        next_sync = parse_iso(last) + timedelta(seconds=3600)
                        next_local = next_sync.astimezone(ZoneInfo(event.timezone)).strftime("%H:%M")
                        warnings.append({"code": "playlist_desync_b", "message": f"{base} · nächster Auto-Sync voraussichtlich {next_local}"})
            # store the expectation for the next change: position + 1, wrap to 1
            _desync_b_prev_track[event.id] = track_id
            nxt = _expected_next_track(db, event.id, song.position_in_playlist)
            if nxt is not None:
                _desync_b_expected[event.id] = nxt
    return warnings


async def disable_active_shuffle(db: Session, spotify_client, playback_token: str | None, now: datetime) -> bool:
    """C5/D-103 shared core: disable an active client shuffle - daemon channel first
    (set_shuffle on the device with a fresh heartbeat), only when that path is
    unavailable or answers ok:false the Web API fallback runs (set_shuffle(false) with
    the playback token). Every disable is audit-logged as playback_command with
    auto:true and its channel. Returns True when a disable was performed."""
    from ..services import audit as audit_svc
    from ..services.playback import daemon_action, daemon_freshness_threshold_sec

    device = db.execute(select(PlaybackDevice)).scalars().first()
    if device is not None and device.last_seen and device.listener_address:
        age = (now - parse_iso(device.last_seen)).total_seconds()
        if age <= daemon_freshness_threshold_sec():
            try:
                result = await daemon_action(db, device.id, "set_shuffle", None, {"state": False})
            except Exception as exc:
                logger.warning("auto-disable shuffle via daemon failed: %s", exc)
                result = {"ok": False}
            if isinstance(result, dict) and result.get("ok"):
                audit_svc.log_action(
                    db, "playback_command",
                    {"auto": True, "channel": "daemon", "action": "set_shuffle", "device_id": device.id, "args": {"state": False}},
                    actor_user_id=None,
                )
                db.commit()
                return True
    # fallback: Web API with the playback token
    if not playback_token:
        return False
    try:
        await spotify_client.set_shuffle(playback_token, False)
    except Exception as exc:
        logger.warning("auto-disable shuffle via web api failed: %s", exc)
        return False
    audit_svc.log_action(
        db, "playback_command",
        {"auto": True, "channel": "web_api", "action": "shuffle", "args": {"state": False}},
        actor_user_id=None,
    )
    db.commit()
    return True


async def _maybe_auto_disable_shuffle(db: Session, spotify_client, playback_token: str, state: dict | None, daemon_playback: dict | None, now: datetime) -> None:
    """D-103: when the global auto_disable_shuffle flag is on, disable an active
    client shuffle detected this tick (Web API shuffle_state true or fresh daemon
    playback.shuffle true) via the shared disable_active_shuffle core (C5). Zero calls
    when no shuffle is active.
    Note: disabling plain shuffle does NOT end Smart Shuffle in the desktop client
    (verified: community reports + the Web API docs expose no Smart-Shuffle toggle)."""
    if (_get_setting(db, "auto_disable_shuffle") or "0") != "1":
        return
    web_shuffle = (state or {}).get("shuffle_state")
    daemon_shuffle = (daemon_playback or {}).get("shuffle")
    if web_shuffle is not True and daemon_shuffle is not True:
        return  # steady state: no call at all
    # D-459 shuffle gate (watchdog path): never disable shuffle while the current
    # deviation is a foreign playlist (watchdog snapshot flag or shared classification)
    watchdog = _watchdog_snapshot(db)
    if watchdog.get("foreign_context") or _raw_queue_state(db, state, watchdog) == "foreign_playlist":
        return
    await disable_active_shuffle(db, spotify_client, playback_token, now)


def record_play_observation(
    db: Session,
    event_id: int,
    spotify_track_id: str,
    observed_via: str,
    started_at: str | None = None,
) -> PlayHistory | None:
    """Record a playback start for a song of the active event (ANF-042, block 7).

    One PlayHistory row per recognized playback start (track change): while the same
    track keeps playing, no new row is written (marker last_play_start_{event_id});
    when the track changes away and back, the song counts again. song_played()
    (removal lock) keeps working unchanged - it only relies on the existence of at
    least one row per song."""
    song = db.execute(
        select(Song).where(Song.event_id == event_id, Song.spotify_track_id == spotify_track_id)
    ).scalar_one_or_none()
    if song is None:
        return None
    marker_key = f"last_play_start_{event_id}"
    marker = db.get(AppSetting, marker_key)
    if marker is not None and marker.value == spotify_track_id:
        return None  # same track still playing: not a new playback start
    entry = PlayHistory(
        event_id=event_id,
        song_id=song.id,
        spotify_track_id=spotify_track_id,
        started_at=started_at or utcnow_iso(),
        observed_via=observed_via,
    )
    db.add(entry)
    if marker is None:
        db.add(AppSetting(key=marker_key, value=spotify_track_id))
    else:
        marker.value = spotify_track_id
    db.flush()
    # D-453: first PlayHistory row of the song -> non-blocking background waveform fetch
    maybe_schedule_waveform_fetch(spotify_track_id)
    return entry


def record_daemon_play_seconds(
    db: Session,
    event_id: int,
    spotify_track_id: str,
    prev_position_ms,
    position_ms,
) -> int:
    """E2: credit daemon-confirmed seconds to the current PlayHistory row of a song.

    Only daemon reports confirm seconds (never web_api). Second t is confirmed when
    the daemon covers exactly that second of this song: all song seconds s with
    prev_position_ms < s*1000 <= position_ms are credited (works for any heartbeat
    interval; with the 1 s default exactly one second per beat). Returns the number
    of newly credited seconds."""
    if not isinstance(position_ms, (int, float)) or isinstance(position_ms, bool):
        return 0
    prev = prev_position_ms if isinstance(prev_position_ms, (int, float)) and not isinstance(prev_position_ms, bool) else 0
    if position_ms <= prev:
        return 0
    ph = (
        db.execute(
            select(PlayHistory)
            .where(PlayHistory.event_id == event_id, PlayHistory.spotify_track_id == spotify_track_id)
            .order_by(PlayHistory.id.desc())
        )
        .scalars()
        .first()
    )
    if ph is None:
        return 0
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    from ..models import PlayConfirmedSecond

    start_sec = int(prev // 1000) + 1
    end_sec = int(position_ms // 1000)
    credited = 0
    for s in range(start_sec, end_sec + 1):
        stmt = sqlite_insert(PlayConfirmedSecond).values(play_history_id=ph.id, second=s)
        stmt = stmt.on_conflict_do_nothing(index_elements=["play_history_id", "second"])
        result = db.execute(stmt)
        credited += result.rowcount or 0
    db.flush()
    # D-457: natural hook - after the credit, evaluate the current PlayHistory row and
    # apply its rating-state transition to the persistent counters exactly once
    from ..services.play_counters import evaluate_play_history_row, song_duration_ms

    evaluate_play_history_row(db, ph, song_duration_ms(db, event_id, spotify_track_id))
    return credited


def play_confirmation(db: Session, play_history_id: int, duration_ms: int) -> tuple[int, bool, bool]:
    """E2: (confirmed_seconds, is_full, is_partial) of one PlayHistory row.

    Full when confirmed_seconds / song_duration >= threshold (exact boundary
    included); partial when at least one second is confirmed but below the
    threshold; zero confirmed seconds = no rating."""
    from ..config import get_settings
    from ..models import PlayConfirmedSecond

    confirmed = db.execute(
        select(func.count(PlayConfirmedSecond.second)).where(PlayConfirmedSecond.play_history_id == play_history_id)
    ).scalar_one()
    threshold = get_settings().play_confirmed_ratio_threshold
    is_full = duration_ms > 0 and confirmed * 1000 >= threshold * duration_ms
    is_partial = confirmed >= 1 and not is_full
    return confirmed, is_full, is_partial



def _clear_sync_pending_commit(db: Session, event_id: int) -> None:
    """D-567: clear the sync-pending marker + commit (sync DB write - callers run it
    via run_in_threadpool so the event loop is never blocked by it)."""
    from ..services.playlist import _clear_sync_pending

    _clear_sync_pending(db, event_id)
    db.commit()


def _initial_sync_done_commit(db: Session, event_id: int) -> None:
    """D-567: mark the initial sync done + commit (sync DB write - callers run it via
    run_in_threadpool so the event loop is never blocked by it)."""
    from ..services.playlist import _set_initial_sync_done

    _set_initial_sync_done(db, event_id)
    db.commit()


def _store_watchdog_last(db: Session, result: dict) -> None:
    """D-567: persist the watchdog snapshot (sync DB write - callers run it via
    run_in_threadpool so the event loop is never blocked by it)."""
    _set_setting(db, "watchdog_last", json.dumps(result, ensure_ascii=False))
    db.commit()


async def watchdog_tick(
    db: Session,
    spotify_client,
    now: datetime | None = None,
) -> dict:
    """Web-API watchdog poll (ANF-110, NFR-005): cross playback state with the daemon report."""
    now = now or datetime.now(timezone.utc)
    result: dict = {"ts": to_iso(now), "warnings": [], "playing": False}
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    playback = db.execute(select(SpotifyAccount).where(SpotifyAccount.account == "playback")).scalar_one_or_none()
    if event is None or playback is None or not playback.access_token:
        result["warnings"].append({"code": "no_active_event_or_token", "message": "Kein aktives Event oder kein Playback-Token"})
        await run_in_threadpool(_store_watchdog_last, db, result)
        return result

    # MOD-384: always use a valid token (refresh before expiry) - the raw stored token
    # 401s on every tick after its 1 h lifetime
    from ..services.playback import get_valid_token

    token = await get_valid_token(db, "playback", spotify_client)
    if token is None:
        result["warnings"].append({"code": "no_active_event_or_token", "message": "Kein aktives Event oder kein Playback-Token"})
        await run_in_threadpool(_store_watchdog_last, db, result)
        return result

    try:
        state = await spotify_client.get_playback_state(token)
    except (QuotaActiveError, QuotaExceededError) as exc:
        # MOD-380/D-075: quota cooldown -> dedicated warning with family + remaining minutes
        remaining = exc.remaining if isinstance(exc, QuotaActiveError) else exc.retry_after
        minutes = max(1, round(remaining / 60))
        result["warnings"].append({
            "code": "quota_cooldown",
            "message": f"Spotify-Quote erschöpft ({exc.family}) – pausiert für ca. {minutes} Min.",
        })
        await run_in_threadpool(_store_watchdog_last, db, result)
        return result
    except ThrottleActiveError as exc:
        # WP-3 (D-081): local family rate limit -> same warning shape, no crash
        minutes = max(1, round(exc.remaining / 60))
        result["warnings"].append({
            "code": "local_throttle",
            "message": f"Lokales Rate-Limit für {exc.family} - pausiert für ca. {minutes} Min.",
        })
        await run_in_threadpool(_store_watchdog_last, db, result)
        return result
    except Exception as exc:
        result["warnings"].append({"code": "watchdog_error", "message": str(exc)})
        await run_in_threadpool(_store_watchdog_last, db, result)
        return result

    if state is None or not state.get("is_playing") and not state.get("device"):
        result["warnings"].append({"code": "no_active_device", "message": "Kein aktives Wiedergabegerät (ANF-110)"})
    if state is not None and not state.get("is_playing"):
        result["warnings"].append({"code": "paused", "message": f"Pausiert seit {state.get('progress_ms', 0)} ms"})
    context = (state or {}).get("context") or {}
    if state is not None and context.get("uri") != f"spotify:playlist:{event.active_playlist_id}":
        result["warnings"].append({"code": "wrong_context", "message": "Falscher Wiedergabe-Kontext (nicht die aktive Playlist)"})

    device = db.execute(select(PlaybackDevice)).scalars().first()
    if device is not None and device.last_seen:
        from ..config import get_settings

        silent_threshold = 5 * get_settings().heartbeat_expected_interval_sec
        age = (now - parse_iso(device.last_seen)).total_seconds()
        if age > silent_threshold:
            result["warnings"].append({"code": "daemon_silent", "message": f"Daemon seit {int(age)} s stumm"})

    currently = state.get("item") if state else None
    if state is not None:
        # D-101/D-102: shuffle/loop cost no extra call - they ride on GET /v1/me/player
        result["shuffle_state"] = state.get("shuffle_state")
        result["repeat_state"] = state.get("repeat_state")
        result["volume_percent"] = (state.get("device") or {}).get("volume_percent")
        result["active_device_id"] = (state.get("device") or {}).get("id")
        result["active_device_name"] = (state.get("device") or {}).get("name")
        result["context_uri"] = context.get("uri") if state else None
        result["foreign_context"] = bool(state) and context.get("uri") != f"spotify:playlist:{event.active_playlist_id}"
    if currently:
        # D-449: carry the cover URLs from the playback payload (64px variant + 300px via
        # pick_cover_300) into the watchdog snapshot, so build_current_playback_state can
        # use them as a fallback when the DB has no cover for the track
        from ..services.playlist import pick_cover_300

        images = ((currently.get("album") or {}).get("images")) or []
        result["current_cover_url"] = images[-1]["url"] if images and images[-1].get("url") else None
        result["current_cover_url_300"] = pick_cover_300(images)
    if currently:
        # pause fix: keep current_track/progress even while paused (paused = true);
        # play history is still only recorded when actually playing (ANF-042)
        result["playing"] = bool(state.get("is_playing"))
        result["current_track"] = currently.get("id")
        # D-459: the snapshot also carries title/artist so the daemon-path track-id
        # adoption in build_current_playback_state can verify a normalized match
        result["current_title"] = currently.get("name")
        result["current_artist"] = ", ".join(a.get("name", "") for a in currently.get("artists") or []) or None
        result["progress_ms"] = state.get("progress_ms", 0)
        result["paused"] = not state.get("is_playing")
        # D-459 cover fallback: a track without any Song or TrackCache row gets exactly
        # one get_track (quota/throttle via SpotifyClient, errors logged, next tick
        # retries) and a TrackCache upsert - no API call when the cache already stands
        fallback_track_id = currently.get("id")
        if fallback_track_id:
            from ..models import TrackCache

            known = (
                db.execute(select(Song.id).where(Song.spotify_track_id == fallback_track_id)).first() is not None
                or db.get(TrackCache, fallback_track_id) is not None
            )
            if not known:
                try:
                    from ..services.playlist import pick_cover_300

                    data = await spotify_client.get_track(fallback_track_id, token)
                    images = (data.get("album") or {}).get("images") or []
                    cache = db.get(TrackCache, fallback_track_id)
                    if cache is None:
                        cache = TrackCache(spotify_track_id=fallback_track_id, fetched_at=utcnow_iso())
                        db.add(cache)
                    cache.title = data.get("name", fallback_track_id)
                    cache.artist = ", ".join(a["name"] for a in data.get("artists", []))
                    cache.duration_ms = data.get("duration_ms", 0)
                    cache.cover_url = images[-1]["url"] if images and images[-1].get("url") else None
                    cache.cover_url_300 = pick_cover_300(images)
                    cache.fetched_at = utcnow_iso()
                    db.commit()
                except Exception as exc:
                    logger.warning("cover fallback get_track failed for %s: %s", fallback_track_id, exc)
        if state.get("is_playing"):
            await run_in_threadpool(record_play_observation, db, event.id, currently.get("id"), observed_via="web_api", started_at=to_iso(now))
    # D-101: playlist syncs are strictly event-driven - no unconditional
    # playlists-family call per tick anymore (steady state = 0 such calls)
    try:
        from ..services.playback import get_valid_token

        admin_token = await get_valid_token(db, "admin", spotify_client)
        if admin_token:
            # E7: desync A/B warnings from the sync evaluation land on the monitoring page
            result["warnings"].extend(
                await _evaluate_playlist_sync(db, spotify_client, event, admin_token, state, _fresh_daemon_playback(db, now), now)
            )
    except (QuotaActiveError, QuotaExceededError, ThrottleActiveError) as exc:
        # MOD-380: log family + remaining seconds instead of the generic message
        remaining = exc.remaining if isinstance(exc, (QuotaActiveError, ThrottleActiveError)) else exc.retry_after
        logger.warning("playlist sync skipped: cooldown/throttle for family %s, %.0fs remaining", exc.family, remaining)
    except Exception as exc:
        logger.warning("playlist sync failed: %s", exc)

    # D-103: auto-disable an active client shuffle when the global flag is on
    try:
        await _maybe_auto_disable_shuffle(db, spotify_client, token, state, _fresh_daemon_playback(db, now), now)
    except Exception as exc:
        logger.warning("auto-disable shuffle failed: %s", exc)

    await run_in_threadpool(_store_watchdog_last, db, result)
    return result


def cleanup_sessions(db, session_store, now: datetime | None = None, idle_timeout_sec: int = 3600) -> int:
    """Drop expired sessions (scheduler-owned session cleanup)."""
    now = now or datetime.now(timezone.utc)
    return session_store.purge_expired(now, idle_timeout_sec)
