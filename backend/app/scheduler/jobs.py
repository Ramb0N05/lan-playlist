"""Scheduler jobs (section 4): sunrise resets, event window, watchdog, session cleanup.

All jobs are plain functions taking an explicit `now` so tests can run them
with a mocked clock (step 10 simulation: scheduler resets with mocked time).
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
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
from ..services import audit, budget
from ..services.sunrise import sunrise_for_day
from ..spotify.client import QuotaActiveError, QuotaExceededError, ThrottleActiveError
from ..timeutil import parse_iso, to_iso, utcnow_iso

logger = logging.getLogger(__name__)

SUNRISE_HORIZON_DAYS = 14

# MOD-357: in-flight guard for heartbeat-triggered immediate watchdog ticks
# (analog to the scheduler's max_instances/coalesce: no tick piles up)
_watchdog_trigger_lock = threading.Lock()
# tests disable the background thread via this flag (S-03: no real Spotify call)
_watchdog_trigger_enabled = True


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
            import asyncio

            from ..db import get_session_factory
            from ..spotify.client import SpotifyClient

            async def _tick() -> None:
                db = get_session_factory()()
                try:
                    await watchdog_tick(db, SpotifyClient())
                finally:
                    db.close()

            asyncio.run(_tick())
        except Exception:
            logger.exception("immediate watchdog tick failed")
        finally:
            _watchdog_trigger_lock.release()

    threading.Thread(target=_run, daemon=True, name="watchdog-immediate").start()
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
    """Compute and store upcoming sunrises for the active event (ANF-012)."""
    now = now or datetime.now(timezone.utc)
    config = db.get(EventConfig, event.id)
    created: list[SunriseTime] = []
    start = parse_iso(event.start_ts)
    for day_index in range(1, SUNRISE_HORIZON_DAYS + 1):
        existing = db.execute(
            select(SunriseTime).where(SunriseTime.event_id == event.id, SunriseTime.day_index == day_index)
        ).scalar_one_or_none()
        if existing is not None:
            continue
        date = start + timedelta(days=day_index - 1)
        if date.date() > (now + timedelta(days=SUNRISE_HORIZON_DAYS)).date():
            break
        source = config.sunrise_source if config else "api"
        sunrise_ts, source_used = await sunrise_for_day(event.location_lat, event.location_lng, date, source)
        row = SunriseTime(event_id=event.id, day_index=day_index, sunrise_ts=to_iso(sunrise_ts), source=source_used)
        db.add(row)
        created.append(row)
    db.flush()
    return created


async def apply_due_resets(db: Session, spotify_client=None, now: datetime | None = None) -> list[int]:
    """Apply sunrise resets whose time has passed (ANF-012, ANF-015). Returns applied day indexes.

    MOD-399 (D-089): after a due reset of an event with auto_shuffle=1 the playlist is
    shuffled exactly once per applied day via shuffle_playlist (admin token like the watchdog)."""
    now = now or datetime.now(timezone.utc)
    applied: list[int] = []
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
    db.commit()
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


def record_play_observation(
    db: Session,
    event_id: int,
    spotify_track_id: str,
    observed_via: str,
    started_at: str | None = None,
) -> PlayHistory | None:
    """Record a playback start for a song of the active event (ANF-042)."""
    song = db.execute(
        select(Song).where(Song.event_id == event_id, Song.spotify_track_id == spotify_track_id)
    ).scalar_one_or_none()
    if song is None:
        return None
    existing = db.execute(
        select(PlayHistory).where(PlayHistory.song_id == song.id)
    ).first()
    if existing is not None:
        return existing
    entry = PlayHistory(
        event_id=event_id,
        song_id=song.id,
        spotify_track_id=spotify_track_id,
        started_at=started_at or utcnow_iso(),
        observed_via=observed_via,
    )
    db.add(entry)
    db.flush()
    return entry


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
        _set_setting(db, "watchdog_last", json.dumps(result, ensure_ascii=False))
        db.commit()
        return result

    # MOD-384: always use a valid token (refresh before expiry) - the raw stored token
    # 401s on every tick after its 1 h lifetime
    from ..services.playback import get_valid_token

    token = await get_valid_token(db, "playback", spotify_client)
    if token is None:
        result["warnings"].append({"code": "no_active_event_or_token", "message": "Kein aktives Event oder kein Playback-Token"})
        _set_setting(db, "watchdog_last", json.dumps(result, ensure_ascii=False))
        db.commit()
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
        _set_setting(db, "watchdog_last", json.dumps(result, ensure_ascii=False))
        db.commit()
        return result
    except ThrottleActiveError as exc:
        # WP-3 (D-081): local family rate limit -> same warning shape, no crash
        minutes = max(1, round(exc.remaining / 60))
        result["warnings"].append({
            "code": "local_throttle",
            "message": f"Lokales Rate-Limit für {exc.family} - pausiert für ca. {minutes} Min.",
        })
        _set_setting(db, "watchdog_last", json.dumps(result, ensure_ascii=False))
        db.commit()
        return result
    except Exception as exc:
        result["warnings"].append({"code": "watchdog_error", "message": str(exc)})
        _set_setting(db, "watchdog_last", json.dumps(result, ensure_ascii=False))
        db.commit()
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
        result["volume_percent"] = (state.get("device") or {}).get("volume_percent")
        result["active_device_id"] = (state.get("device") or {}).get("id")
        result["active_device_name"] = (state.get("device") or {}).get("name")
        result["context_uri"] = context.get("uri") if state else None
        result["foreign_context"] = bool(state) and context.get("uri") != f"spotify:playlist:{event.active_playlist_id}"
    if currently:
        # pause fix: keep current_track/progress even while paused (paused = true);
        # play history is still only recorded when actually playing (ANF-042)
        result["playing"] = bool(state.get("is_playing"))
        result["current_track"] = currently.get("id")
        result["progress_ms"] = state.get("progress_ms", 0)
        result["paused"] = not state.get("is_playing")
        if state.get("is_playing"):
            record_play_observation(db, event.id, currently.get("id"), observed_via="web_api", started_at=to_iso(now))
    # MOD-399 (D-089): a pending shuffle marker is handled BEFORE the snapshot-gated
    # sync; while the marker exists the stored snapshot counts as valid, so the sync
    # must not pull the intermediate Spotify state back into the DB
    try:
        from ..services.playlist import ensure_playlist_synced, resume_pending_shuffle

        from ..services.playback import get_valid_token

        admin_token = await get_valid_token(db, "admin", spotify_client)
        if admin_token:
            resumed = await resume_pending_shuffle(db, spotify_client, event, admin_token)
            if not resumed:
                await ensure_playlist_synced(db, spotify_client, event, admin_token)
            else:
                from ..services.playlist import _get_shuffle_marker

                if _get_shuffle_marker(db, event.id) is None:
                    await ensure_playlist_synced(db, spotify_client, event, admin_token)
    except (QuotaActiveError, QuotaExceededError, ThrottleActiveError) as exc:
        # MOD-380: log family + remaining seconds instead of the generic message
        remaining = exc.remaining if isinstance(exc, (QuotaActiveError, ThrottleActiveError)) else exc.retry_after
        logger.warning("playlist sync skipped: cooldown/throttle for family %s, %.0fs remaining", exc.family, remaining)
    except Exception as exc:
        logger.warning("playlist sync failed: %s", exc)

    _set_setting(db, "watchdog_last", json.dumps(result, ensure_ascii=False))
    db.commit()
    return result


def cleanup_sessions(db, session_store, now: datetime | None = None, idle_timeout_sec: int = 3600) -> int:
    """Drop expired sessions (scheduler-owned session cleanup)."""
    now = now or datetime.now(timezone.utc)
    return session_store.purge_expired(now, idle_timeout_sec)
