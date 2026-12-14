"""Reset-time tests (block 12): KAD crossing, Mars double-use lock, fixed time, modes.

No real network: open-meteo and the Skyfield ephemeris are mocked (S-03); the CI
integration job (integration.yml) is the only place allowed to call them for real.
"""

from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.services import reset_time


def _hours(day, start=0, count=24):
    base = datetime(day.year, day.month, day.day)
    return [base + timedelta(hours=start + i) for i in range(count)]


# --- KAD crossing (acceptance criteria 1-3 of the KAD spec) ---


def test_kad_day_start_known_crossing_interpolated_to_minute():
    # mean of the day = 10; hours 11..13: 12, 10.5, 8 -> crossing between 12 and 13
    day = date(2026, 3, 10)
    times = _hours(day)
    temps = [10.0] * 24
    temps[11] = 12.0
    temps[12] = 10.5
    temps[13] = 8.0
    result = reset_time.kad_day_start(times, temps)
    assert result is not None
    # mean = (21*10 + 12 + 10.5 + 8)/24 = 240.5/24; crossing between h12 (10.5) and h13 (8)
    mean = 240.5 / 24
    frac = (10.5 - mean) / (10.5 - 8.0)
    expected = times[12] + frac * (times[13] - times[12])
    assert abs((result - expected).total_seconds()) <= 60  # within +/-1 minute


def test_kad_day_start_no_crossing_after_11_returns_none():
    day = date(2026, 3, 10)
    times = _hours(day)
    temps = [10.0] * 24  # never below the mean after 11:00 -> frost day
    assert reset_time.kad_day_start(times, temps) is None


def test_kad_day_start_multiple_crossings_first_wins():
    day = date(2026, 3, 10)
    times = _hours(day)
    temps = [10.0] * 24
    temps[11] = 14.0
    temps[12] = 6.0   # first crossing between 11 and 12
    temps[13] = 14.0
    temps[14] = 6.0   # second crossing between 13 and 14 - must be ignored
    result = reset_time.kad_day_start(times, temps)
    assert result is not None
    assert times[11] <= result < times[13]
    mean = sum(temps) / len(temps)
    frac = (14.0 - mean) / (14.0 - 6.0)
    expected = times[11] + frac * (times[12] - times[11])
    assert abs((result - expected).total_seconds()) <= 60


def test_kad_day_start_missing_hour_values_treated_as_frost_day():
    day = date(2026, 3, 10)
    times = _hours(day)
    temps = [10.0] * 24
    temps[15] = None  # missing value -> frost day per spec
    assert reset_time.kad_day_start(times, temps) is None


# --- fixed time mode ---


def test_parse_fixed_time_valid_and_invalid():
    assert reset_time.parse_fixed_time("06:30") == dtime(6, 30)
    assert reset_time.parse_fixed_time("23:59") == dtime(23, 59)
    assert reset_time.parse_fixed_time("24:00") is None
    assert reset_time.parse_fixed_time("6:30") is None
    assert reset_time.parse_fixed_time("ab:cd") is None
    assert reset_time.parse_fixed_time(None) is None


async def test_fixed_mode_uses_configured_time_in_event_timezone(db, event):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    cfg.sunrise_source = "fixed"
    cfg.reset_fixed_time = "07:15"
    db.commit()
    day = date(2026, 3, 10)
    ts, source = await reset_time.compute_reset_utc(event, cfg, day, db)
    assert source == "fixed"
    local = ts.astimezone(ZoneInfo(event.timezone))
    assert (local.hour, local.minute) == (7, 15)
    assert local.date() == day


# --- Mars double-use lock (KAD spec 5.2 / acceptance criterion 4) ---


async def test_kad_mars_never_uses_same_fallback_twice_in_a_row(db, event, monkeypatch):
    from app.models import AppSetting, EventConfig

    cfg = db.get(EventConfig, event.id)
    cfg.sunrise_source = "kad_mars"
    db.commit()

    # frost day: no crossing (constant temps)
    monkeypatch.setattr(reset_time, "fetch_hourly_temps", lambda *a, **k: (_hours(date.today()), [10.0] * 24))
    rises = [datetime(2026, 3, 10, 20, 0, tzinfo=timezone.utc), datetime(2026, 3, 11, 21, 30, tzinfo=timezone.utc)]
    seq = {"i": 0}

    def fake_rise(body, after, lat, lng, days=2.0, elevation_m=0.0):
        idx = min(seq["i"], len(rises) - 1)
        seq["i"] += 1
        return rises[idx]

    monkeypatch.setattr(reset_time, "body_rise_utc", fake_rise)
    day = date.today()
    ts1, src1 = await reset_time.compute_reset_utc(event, cfg, day, db)
    assert src1 == "kad_mars" and ts1 == rises[0]
    # second frost day: the same candidate rise must be skipped -> next rise
    ts2, src2 = await reset_time.compute_reset_utc(event, cfg, day + timedelta(days=1), db)
    assert src2 == "kad_mars" and ts2 == rises[1] and ts2 != ts1
    assert db.get(AppSetting, f"last_mars_fallback_{event.id}").value == rises[1].isoformat()


async def test_kad_sun_falls_back_to_sunrise_on_frost_day(db, event, monkeypatch):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    cfg.sunrise_source = "kad_sun"
    db.commit()
    monkeypatch.setattr(reset_time, "fetch_hourly_temps", lambda *a, **k: (_hours(date.today()), [10.0] * 24))
    expected = datetime(2026, 6, 21, 2, 43, tzinfo=timezone.utc)
    monkeypatch.setattr(reset_time, "sunrise_utc", lambda *a, **k: expected)
    ts, source = await reset_time.compute_reset_utc(event, cfg, date.today(), db)
    assert source == "kad_sun" and ts == expected


async def test_kad_mode_uses_crossing_when_present(db, event, monkeypatch):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    cfg.sunrise_source = "kad_sun"
    db.commit()
    today = date.today()
    times = _hours(today)
    temps = [10.0] * 24
    temps[15] = 14.0
    temps[16] = 6.0
    monkeypatch.setattr(reset_time, "fetch_hourly_temps", lambda *a, **k: (times, temps))

    def boom(*a, **k):
        raise AssertionError("sunrise fallback must not be called when a crossing exists")

    monkeypatch.setattr(reset_time, "sunrise_utc", boom)
    ts, source = await reset_time.compute_reset_utc(event, cfg, today, db)
    assert source == "kad_sun"
    assert ts.astimezone(ZoneInfo(event.timezone)).date() == today


async def test_weather_failure_is_time_frozen(db, event, monkeypatch):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    cfg.sunrise_source = "kad_sun"
    db.commit()

    def failing(*a, **k):
        raise RuntimeError("open-meteo down")

    monkeypatch.setattr(reset_time, "fetch_hourly_temps", failing)
    assert await reset_time.compute_reset_utc(event, cfg, date.today(), db) is None


# --- mode vocabulary / labels ---


def test_reset_modes_and_labels():
    assert reset_time.RESET_MODES == ("fixed", "kad_mars", "kad_sun", "mars", "sunrise")
    assert reset_time.DEFAULT_RESET_MODE == "sunrise"
    assert reset_time.RESET_MODE_LABELS["sunrise"] == "Sonnenaufgang"
    assert reset_time.RESET_MODE_LABELS["mars"] == "Marsaufgang"
    for mode in reset_time.RESET_MODES:
        assert mode in reset_time.RESET_MODE_LABELS


def test_ephemeris_availability_is_a_file_check_only(monkeypatch, tmp_path):
    monkeypatch.setattr(reset_time, "data_dir", lambda: tmp_path)
    assert reset_time.ephemeris_available() is False
    (tmp_path / "de421.bsp").write_bytes(b"x")
    assert reset_time.ephemeris_available() is True


# --- D-443: backend labels identical to the frontend dropdown texts ---


def test_reset_mode_labels_match_frontend_dropdown():
    # exact texts of lib/resetModes.ts RESET_MODE_OPTIONS (D-443)
    assert reset_time.RESET_MODE_LABELS == {
        "fixed": "Bürokratenmodus",
        "mars": "Marsaufgang",
        "kad_mars": "Nachts ist es kälter als Draußen (Mars Modus)",
        "kad_sun": "Nachts ist es kälter als Draußen",
        "sunrise": "Sonnenaufgang",
    }


# --- D-444: source change recomputes the reset time immediately ---


def _admin(db):
    from app.models import User

    u = User(username="admin-d444", role="admin", password_hash="x", login_disabled=0, created_at="2026-01-01T00:00:00+00:00")
    db.add(u)
    db.commit()
    return u


async def test_update_event_reset_field_recomputes_immediately(db, event):
    from sqlalchemy import select

    from app.models import AppSetting, EventConfig, SunriseTime
    from app.routes import admin_event
    from app.schemas import EventUpdateRequest
    from app.scheduler import jobs

    cfg = db.get(EventConfig, event.id)
    cfg.sunrise_source = "fixed"
    cfg.reset_fixed_time = "06:00"
    db.commit()
    await jobs.ensure_sunrise_times(db, event)  # fills the rows + the 6 h marker
    db.commit()
    assert db.get(AppSetting, f"reset_times_computed_at_{event.id}") is not None
    day1 = db.execute(select(SunriseTime).where(SunriseTime.event_id == event.id, SunriseTime.day_index == 1)).scalar_one()
    old_ts = day1.sunrise_ts

    # D-444: changing the fixed time via PUT /api/admin/events/{id} must recompute at
    # once (the 6 h throttle would otherwise keep the old row)
    await admin_event.update_event(event.id, EventUpdateRequest(reset_fixed_time="07:30"), db, _admin(db))
    db.expire_all()
    day1 = db.execute(select(SunriseTime).where(SunriseTime.event_id == event.id, SunriseTime.day_index == 1)).scalar_one()
    assert day1.sunrise_ts != old_ts
    local = datetime.fromisoformat(day1.sunrise_ts).astimezone(ZoneInfo(event.timezone))
    assert (local.hour, local.minute) == (7, 30)


async def test_update_config_source_change_recomputes_immediately(db, event):
    from sqlalchemy import select

    from app.models import EventConfig, SunriseTime
    from app.routes import admin_event
    from app.schemas import EventConfigUpdateRequest
    from app.scheduler import jobs

    cfg = db.get(EventConfig, event.id)
    cfg.sunrise_source = "fixed"
    cfg.reset_fixed_time = "06:00"
    db.commit()
    await jobs.ensure_sunrise_times(db, event)
    db.commit()
    old = db.execute(select(SunriseTime).where(SunriseTime.event_id == event.id, SunriseTime.day_index == 1)).scalar_one().sunrise_ts

    await admin_event.update_config(event.id, EventConfigUpdateRequest(sunrise_source="fixed", reset_fixed_time="09:45"), db, _admin(db))
    db.expire_all()
    new = db.execute(select(SunriseTime).where(SunriseTime.event_id == event.id, SunriseTime.day_index == 1)).scalar_one().sunrise_ts
    assert new != old
    local = datetime.fromisoformat(new).astimezone(ZoneInfo(event.timezone))
    assert (local.hour, local.minute) == (9, 45)


async def test_update_event_irrelevant_field_does_not_recompute(db, event, monkeypatch):
    from app.models import EventConfig
    from app.routes import admin_event
    from app.schemas import EventUpdateRequest
    from app.scheduler import jobs

    cfg = db.get(EventConfig, event.id)
    cfg.sunrise_source = "fixed"
    cfg.reset_fixed_time = "06:00"
    db.commit()
    calls = []
    real = jobs.ensure_sunrise_times

    async def spy(db_, event_, now=None):
        calls.append(event_.id)
        return await real(db_, event_, now)

    monkeypatch.setattr(jobs, "ensure_sunrise_times", spy)
    await admin_event.update_event(event.id, EventUpdateRequest(name="Neuer Name"), db, _admin(db))
    assert calls == [], "D-444: a pure name change must not trigger a recompute"


async def test_recompute_keeps_applied_days_untouched(db, event):
    from sqlalchemy import select

    from app.models import AppSetting, EventConfig, SunriseTime
    from app.routes import admin_event
    from app.schemas import EventConfigUpdateRequest

    cfg = db.get(EventConfig, event.id)
    cfg.sunrise_source = "fixed"
    cfg.reset_fixed_time = "06:00"
    db.add(AppSetting(key=f"sunrise_applied_{event.id}", value="1"))
    applied_ts = "2020-01-01T05:00:00+00:00"  # already applied day 1 - frozen row
    db.add(SunriseTime(event_id=event.id, day_index=1, sunrise_ts=applied_ts, source="fixed"))
    db.commit()

    await admin_event.update_config(event.id, EventConfigUpdateRequest(reset_fixed_time="08:00"), db, _admin(db))
    db.expire_all()
    day1 = db.execute(select(SunriseTime).where(SunriseTime.event_id == event.id, SunriseTime.day_index == 1)).scalar_one()
    assert day1.sunrise_ts == applied_ts, "D-444: applied days must not be rewritten"
    day2 = db.execute(select(SunriseTime).where(SunriseTime.event_id == event.id, SunriseTime.day_index == 2)).scalar_one()
    local = datetime.fromisoformat(day2.sunrise_ts).astimezone(ZoneInfo(event.timezone))
    assert (local.hour, local.minute) == (8, 0)
