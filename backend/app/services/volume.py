"""Volume modes (everyone / admin / schedule): channel selection, volume application
on the configured channel and the per-event schedule curve (linear interpolation
with wrap-around over midnight, minute resolution)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AppSetting, Event, EventConfig, EventVolumeSchedule, PlaybackDevice
from ..spotify.client import SpotifyClient
from ..timeutil import parse_iso
from . import audit
from .playback import daemon_action, daemon_freshness_threshold_sec, webapi_action

VOLUME_MODES = ("everyone", "admin", "schedule")
VOLUME_CHANNELS = ("webapi", "daemon_os", "daemon_spotify")
DEFAULT_VOLUME_MODE = "admin"
DEFAULT_VOLUME_CHANNEL = "webapi"

MINUTES_PER_DAY = 1440


def get_volume_channel(db: Session) -> str:
    """Global volume channel for ALL volume set operations (public slider, admin
    actions, schedule), persisted in app_settings; invalid/missing -> webapi."""
    row = db.get(AppSetting, "volume_channel")
    channel = row.value if row else None
    return channel if channel in VOLUME_CHANNELS else DEFAULT_VOLUME_CHANNEL


def set_volume_channel(db: Session, channel: str, actor_id: int | None) -> None:
    if channel not in VOLUME_CHANNELS:
        raise ValueError(f"Unbekannter Lautstärke-Kanal: {channel}")
    row = db.get(AppSetting, "volume_channel")
    old_value = row.value if row else None
    if row is None:
        row = AppSetting(key="volume_channel", value=channel)
        db.add(row)
    else:
        row.value = channel
    audit.log_action(
        db, "config_change",
        {"key": "volume_channel", "old_value": old_value, "new_value": channel},
        actor_user_id=actor_id,
    )
    db.commit()


def get_event_volume_mode(db: Session, event: Event) -> str:
    """Volume mode of the event's config, falling back to the default."""
    cfg = db.get(EventConfig, event.id)
    mode = cfg.volume_mode if cfg else None
    return mode if mode in VOLUME_MODES else DEFAULT_VOLUME_MODE


def _first_fresh_device(db: Session) -> PlaybackDevice | None:
    """First playback device whose last heartbeat is still fresh."""
    now = datetime.now(timezone.utc)
    threshold = daemon_freshness_threshold_sec()
    devices = db.execute(select(PlaybackDevice).order_by(PlaybackDevice.last_seen.desc())).scalars().all()
    for device in devices:
        if not device.last_seen:
            continue
        try:
            if (now - parse_iso(device.last_seen)).total_seconds() <= threshold:
                return device
        except Exception:
            continue
    return None


# B5: in-memory cache of the daemon-side volume read (5 s) so /api/public/status does
# not query the daemon on every poll
VOLUME_CACHE_TTL_SEC = 5.0
VOLUME_FALLBACK_PERCENT = 50
_volume_read_cache: dict = {"ts": 0.0, "value": None}


def _reset_volume_read_cache() -> None:
    """Test hook: clear the in-memory volume read cache."""
    _volume_read_cache["ts"] = 0.0
    _volume_read_cache["value"] = None


async def current_volume_percent(db: Session, watchdog: dict) -> int:
    """B5: volume_percent follows the configured volume channel (webapi | daemon_os |
    daemon_spotify): webapi -> the Web API volume of the active device (watchdog value);
    daemon_os -> daemon command get_device_volume (default sink); daemon_spotify ->
    get_volume (Spotify sink input). Daemon reads happen on demand with a 5 s
    in-memory cache; 50 only as fallback when the channel cannot be determined
    (no fresh device / daemon error)."""
    channel = get_volume_channel(db)
    if channel == "webapi":
        value = watchdog.get("volume_percent")
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else VOLUME_FALLBACK_PERCENT
    now = time.time()
    cached = _volume_read_cache["value"]
    if cached is not None and now - _volume_read_cache["ts"] < VOLUME_CACHE_TTL_SEC:
        return int(cached)
    value = None
    device = _first_fresh_device(db)
    if device is not None:
        action = "get_volume" if channel == "daemon_spotify" else "get_device_volume"
        try:
            result = await daemon_action(db, device.id, action, None)
            state = result.get("state") or {}
            pct = state.get("percent")
            if isinstance(pct, (int, float)) and not isinstance(pct, bool):
                value = int(pct)
        except Exception:
            value = None
    if value is None:
        value = VOLUME_FALLBACK_PERCENT
    _volume_read_cache["ts"] = now
    _volume_read_cache["value"] = value
    return value


async def apply_volume(db: Session, percent: int, actor_id: int | None, source: str, spotify_client=None) -> dict:
    """Set the volume on the globally configured channel. source is recorded in the
    audit entry ("public", "admin", "schedule"); actor_id is None for public/schedule."""
    if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
        raise ValueError("percent muss eine ganze Zahl zwischen 0 und 100 sein")
    channel = get_volume_channel(db)
    if channel == "webapi":
        watchdog_raw = db.get(AppSetting, "watchdog_last")
        watchdog = json.loads(watchdog_raw.value) if watchdog_raw else {}
        result = await webapi_action(
            db, "volume", spotify_client or SpotifyClient(), actor_id,
            {"percent": percent, "device_id": watchdog.get("active_device_id")},
        )
    else:
        device = _first_fresh_device(db)
        if device is None:
            return {"ok": False, "error": {"code": "daemon_unreachable", "message": "Daemon nicht erreichbar (kein Heartbeat)"}}
        action = "volume" if channel == "daemon_spotify" else "device_volume"
        result = await daemon_action(db, device.id, action, actor_id, {"percent": percent})
    audit.log_action(
        db, "playback_command",
        {"action": "volume", "channel": channel, "args": {"percent": percent}, "source": source},
        actor_user_id=actor_id,
    )
    db.commit()
    return result


def resolve_schedule_percent(points: list[tuple[int, int]], minute: int) -> int | None:
    """Interpolated schedule value at minute_of_day (0..1439): 0 points -> None,
    1 point -> constant, else linear between neighbouring sorted points with
    wrap-around over midnight (segment from the last to the first point runs
    over 1440). Result rounded to int, clamped 0..100."""
    pts = sorted((int(m), int(p)) for m, p in points)
    if not pts:
        return None
    if len(pts) == 1:
        return max(0, min(100, pts[0][1]))
    m = int(minute) % MINUTES_PER_DAY
    n = len(pts)
    for i in range(n):
        a_min, a_pct = pts[i]
        b_min, b_pct = pts[(i + 1) % n]
        start = a_min
        end = b_min if i < n - 1 else b_min + MINUTES_PER_DAY
        mm = m if m >= start else m + MINUTES_PER_DAY
        if start <= mm < end:
            span = end - start
            if span <= 0:
                return max(0, min(100, b_pct))
            t = (mm - start) / span
            return max(0, min(100, int(round(a_pct + t * (b_pct - a_pct)))))
    return max(0, min(100, pts[-1][1]))


def compute_event_minute(event: Event, now: datetime) -> int:
    """Minute of the event day (0..1439) for now, in the event's timezone."""
    local = now.astimezone(ZoneInfo(event.timezone))
    return local.hour * 60 + local.minute


async def apply_scheduled_volume(db: Session, spotify_client=None, now: datetime | None = None) -> dict | None:
    """Apply the schedule curve of the active event when its mode is "schedule" and the
    interpolated value differs from the last applied one (app_settings marker
    volume_schedule_last_{event_id}). Returns the applied result or None."""
    now = now or datetime.now(timezone.utc)
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    if event is None:
        return None
    if get_event_volume_mode(db, event) != "schedule":
        return None
    points = [
        (row.minute_of_day, row.percent)
        for row in db.execute(select(EventVolumeSchedule).where(EventVolumeSchedule.event_id == event.id)).scalars().all()
    ]
    percent = resolve_schedule_percent(points, compute_event_minute(event, now))
    if percent is None:
        return None
    marker = db.get(AppSetting, f"volume_schedule_last_{event.id}")
    if marker is not None and marker.value == str(percent):
        return None
    result = await apply_volume(db, percent, None, "schedule", spotify_client)
    if isinstance(result, dict) and result.get("ok") is not False:
        if marker is None:
            marker = AppSetting(key=f"volume_schedule_last_{event.id}", value=str(percent))
            db.add(marker)
        else:
            marker.value = str(percent)
        db.commit()
    return result
