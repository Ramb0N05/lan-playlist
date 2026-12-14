"""CI integration test (block 12e): REAL open-meteo + REAL JPL ephemeris de421.bsp.

Runs only when RESET_TIME_INTEGRATION=1 is set (the integration workflow sets it);
skipped in every local/CI unit-test run (S-03). For a fixed coordinate it recomputes
one sunrise, one Mars rise and one KAD crossing for real, with tolerance windows
against false alarms and retries on API errors.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("RESET_TIME_INTEGRATION"), reason="CI integration job only (S-03)")

from app.services import reset_time  # noqa: E402

LAT, LNG = 52.52, 13.405  # Berlin
TZ = "Europe/Berlin"


def _retry(fn, attempts=3):
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last = exc
    raise last


def test_real_sunrise_berlin_summer_solstice():
    # Berlin 2026-06-21: sunrise ~02:43 UTC (04:43 CEST); tolerance +/-15 min
    day = date(2026, 6, 21)
    ts = _retry(lambda: reset_time.sunrise_utc(LAT, LNG, day))
    assert ts is not None
    expected = datetime(2026, 6, 21, 2, 43, tzinfo=timezone.utc)
    assert abs((ts - expected).total_seconds()) <= 15 * 60, f"sunrise {ts} vs expected {expected}"


def test_real_mars_rise_within_48h():
    now = datetime.now(timezone.utc)
    rise = _retry(lambda: reset_time.body_rise_utc("Mars", now, LAT, LNG, days=2.0))
    assert rise is not None
    assert now < rise <= now + timedelta(hours=49)  # acceptance criterion 5 window


def test_real_kad_crossing_or_frost_fallback():
    today = datetime.now(ZoneInfo(TZ)).date()
    times, temps = _retry(lambda: reset_time.fetch_hourly_temps(LAT, LNG, TZ))
    assert len(times) == len(temps) and len(times) >= 24
    todays = [(t, v) for t, v in zip(times, temps) if t.date() == today]
    crossing = reset_time.kad_day_start([t for t, _ in todays], [v for _, v in todays])
    if crossing is None:
        return  # frost day: fallback path, also valid
    local = crossing.replace(tzinfo=ZoneInfo(TZ))
    assert local.date() == today
    assert local.hour >= 11  # never before 11:00 local
    assert local <= datetime.combine(today, datetime.max.time(), tzinfo=ZoneInfo(TZ))
