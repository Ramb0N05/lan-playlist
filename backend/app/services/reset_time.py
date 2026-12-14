"""Reset-time computation (block 12): Skyfield replaces the former external sunrise
web API and the previous local sun library entirely.

Modes (EventConfig.sunrise_source):
  - "sunrise":  Skyfield sunrise (topocentric topos from the event's lat/lng)
  - "mars":     topocentric Mars rise, horizon -0.5667 deg (includes refraction)
  - "kad_sun":  KAD day start (first downward crossing of the day's mean temperature
                at/after 11:00 local, linear interpolation to the minute); frost-day
                fallback: Skyfield sunrise
  - "kad_mars": same KAD crossing; frost-day fallback: topocentric Mars rise with the
                double-use lock (the same rise may not serve two consecutive frost days)
  - "fixed":    fixed daily time (EventConfig.reset_fixed_time, hh:mm, event timezone)

External access lives only in this module: the JPL ephemeris de421.bsp is loaded once
from the data volume (offline afterwards) and open-meteo supplies the hourly
temperatures. Unit tests mock both (S-03); only the CI integration job may call them
for real.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

RESET_MODES = ("fixed", "kad_mars", "kad_sun", "mars", "sunrise")
DEFAULT_RESET_MODE = "sunrise"
# D-443: identical texts as the frontend reset-mode dropdown (lib/resetModes.ts RESET_MODE_OPTIONS)
RESET_MODE_LABELS = {
    "fixed": "Bürokratenmodus",
    "kad_mars": "Nachts ist es kälter als Draußen (Mars Modus)",
    "kad_sun": "Nachts ist es kälter als Draußen",
    "mars": "Marsaufgang",
    "sunrise": "Sonnenaufgang",
}

EPHEMERIS_FILE = "de421.bsp"
MARS_HORIZON_DEG = -0.5667  # refraction-corrected horizon for body rises
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
KAD_MIN_HOUR = 11
_FIXED_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

_eph = None
_eph_failed = False


def data_dir() -> Path:
    """Data volume directory derived from the SQLite DATABASE_URL (/app/data in the container)."""
    from ..config import get_settings

    url = get_settings().database_url
    if url.startswith("sqlite:///"):
        path = url[len("sqlite:///"):]
        if path and path != ":memory:":
            return Path(path).parent
    return Path.cwd()


def ephemeris_path() -> Path:
    return data_dir() / EPHEMERIS_FILE


def ephemeris_available() -> bool:
    """True when de421.bsp already sits in the data volume (no network check)."""
    return ephemeris_path().is_file()


def get_ephemeris():
    """Load de421.bsp via Skyfield's Loader rooted at the data dir: downloaded once on
    first use, found again offline afterwards. None when loading fails."""
    global _eph, _eph_failed
    if _eph is not None:
        return _eph
    if _eph_failed:
        return None
    try:
        from skyfield.api import Loader

        loader = Loader(str(data_dir()), verbose=False)
        _eph = loader(EPHEMERIS_FILE)
    except Exception as exc:
        logger.warning("ephemeris %s could not be loaded: %s", EPHEMERIS_FILE, exc)
        _eph_failed = True
        return None
    return _eph


def _timescale():
    from skyfield.api import load

    return load.timescale(builtin=True)  # builtin deltas: no network for the timescale


def _topos(lat: float, lng: float, elevation_m: float = 0.0):
    from skyfield.api import wgs84

    return wgs84.latlon(lat, lng, elevation_m=elevation_m)


def sunrise_utc(lat: float, lng: float, day: date, elevation_m: float = 0.0) -> datetime | None:
    """First sunrise (UTC) on the given local calendar day at the topos; None when the
    ephemeris is missing or no rise exists that day (polar day/night)."""
    eph = get_ephemeris()
    if eph is None:
        return None
    from skyfield.almanac import find_discrete, sunrise_sunset

    ts = _timescale()
    is_day = sunrise_sunset(eph, _topos(lat, lng, elevation_m))
    t0 = ts.from_datetime(datetime(day.year, day.month, day.day, tzinfo=timezone.utc))
    t1 = ts.from_datetime(datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1))
    times, states = find_discrete(t0, t1, is_day)
    for t, up in zip(times, states):
        if bool(up):
            return t.utc_datetime()
    return None


def body_rise_utc(body_name: str, after_utc: datetime, lat: float, lng: float, days: float = 2.0, elevation_m: float = 0.0) -> datetime | None:
    """First rise of a body after after_utc within `days` (UTC), topocentric with the
    refraction-corrected horizon (block 12 / KAD spec 6.5). None when unavailable."""
    eph = get_ephemeris()
    if eph is None:
        return None
    from skyfield.almanac import find_discrete, risings_and_settings

    ts = _timescale()
    is_up = risings_and_settings(eph, eph[body_name], _topos(lat, lng, elevation_m), horizon_degrees=MARS_HORIZON_DEG)
    t0 = ts.from_datetime(after_utc)
    t1 = ts.from_datetime(after_utc + timedelta(days=days))
    times, states = find_discrete(t0, t1, is_up)
    for t, up in zip(times, states):
        if bool(up):
            return t.utc_datetime()
    return None


def kad_day_start(times: list[datetime], temps: list, min_hour: int = KAD_MIN_HOUR) -> datetime | None:
    """First downward crossing of the day's mean temperature at/after min_hour (local,
    naive): a pair (h_i, h_{i+1}) with T(h_i) >= mean > T(h_{i+1}), linearly interpolated
    to minute precision. None = frost day (KAD spec 6.3, acceptance criteria 1-3)."""
    if not temps or any(v is None for v in temps):
        return None  # missing hour values -> treated as frost day
    mean = sum(temps) / len(temps)
    for t0, t1, v0, v1 in zip(times, times[1:], temps, temps[1:]):
        if t0.hour < min_hour or v0 < mean or v1 >= mean:
            continue
        frac = (v0 - mean) / (v0 - v1)
        return t0 + frac * (t1 - t0)
    return None


def fetch_hourly_temps(lat: float, lon: float, tz_name: str, days: int = 2, retries: int = 3) -> tuple[list[datetime], list]:
    """Hourly 2 m temperatures (local time) from open-meteo for today+tomorrow; 3 attempts
    with exponentially growing timeout, raises when all fail (KAD spec 6.4)."""
    url = (
        f"{OPEN_METEO_URL}?latitude={lat}&longitude={lon}"
        f"&hourly=temperature_2m&forecast_days={days}&timezone={tz_name.replace('/', '%2F')}"
    )
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=10 * (2 ** attempt)) as resp:
                data = json.load(resp)
            times = [datetime.fromisoformat(t) for t in data["hourly"]["time"]]
            return times, data["hourly"]["temperature_2m"]
        except Exception as exc:
            last_exc = exc
            logger.warning("open-meteo attempt %d/%d failed: %s", attempt + 1, retries, exc)
            time.sleep(0.5 * (2 ** attempt))
    raise RuntimeError(f"open-meteo unavailable after {retries} attempts: {last_exc}")


def parse_fixed_time(value: str | None) -> dtime | None:
    """Parse a persisted hh:mm reset time; None when unset or malformed."""
    if not value:
        return None
    m = _FIXED_TIME_RE.match(value.strip())
    if not m:
        return None
    return dtime(int(m.group(1)), int(m.group(2)))


async def compute_reset_utc(event, config, local_day: date, db=None) -> tuple[datetime, str] | None:
    """Reset (day start) of the event day `local_day` as (UTC datetime, source).

    None = TIME FROZEN: the day start cannot be computed right now (ephemeris missing,
    weather fetch failed, no rise within 48 h) - the caller writes no row and the day
    keeps running (KAD spec section 7)."""
    mode = config.sunrise_source if config is not None else DEFAULT_RESET_MODE
    tz = ZoneInfo(event.timezone)
    lat, lng = event.location_lat, event.location_lng
    midnight_local = datetime(local_day.year, local_day.month, local_day.day, tzinfo=tz)
    if mode == "fixed":
        t = parse_fixed_time(getattr(config, "reset_fixed_time", None)) or dtime(6, 0)
        return midnight_local.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0).astimezone(timezone.utc), "fixed"
    if mode == "sunrise":
        rise = sunrise_utc(lat, lng, local_day)
        return (rise, "sunrise") if rise is not None else None
    if mode == "mars":
        rise = body_rise_utc("Mars", midnight_local.astimezone(timezone.utc), lat, lng)
        return (rise, "mars") if rise is not None else None
    # KAD modes: crossing first, frost-day fallback of the mode
    try:
        times, temps = fetch_hourly_temps(lat, lng, event.timezone)
    except Exception:
        return None  # weather unavailable -> TIME FROZEN
    todays = [(t, v) for t, v in zip(times, temps) if t.date() == local_day]
    crossing = kad_day_start([t for t, _ in todays], [v for _, v in todays]) if todays else None
    if crossing is not None:
        return crossing.replace(tzinfo=tz).astimezone(timezone.utc), mode
    if mode == "kad_sun":
        rise = sunrise_utc(lat, lng, local_day)
        return (rise, "kad_sun") if rise is not None else None
    # kad_mars fallback with the double-use lock (KAD spec 5.2)
    after = midnight_local.astimezone(timezone.utc)
    rise = body_rise_utc("Mars", after, lat, lng)
    if rise is None:
        return None
    if db is not None:
        from ..models import AppSetting

        key = f"last_mars_fallback_{event.id}"
        row = db.get(AppSetting, key)
        if row is not None and row.value == rise.isoformat():
            nxt = body_rise_utc("Mars", rise + timedelta(minutes=1), lat, lng)
            if nxt is None:
                return None  # TIME FROZEN
            rise = nxt
        if row is None:
            db.add(AppSetting(key=key, value=rise.isoformat()))
        else:
            row.value = rise.isoformat()
        db.flush()
    return rise, "kad_mars"
