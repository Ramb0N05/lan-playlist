"""Validation chain tests (ANF-002, ANF-005, ANF-011, ANF-016, ANF-020, ANF-033, ANF-035, ANF-036)."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import EventConfig, Song, SunriseTime, UserEventState
from app.services import budget
from app.services.validation_chain import ChainContext, ChainViolation, duplicate_in_playlist, run_chain
from app.timeutil import to_iso


def _ctx(db, event, user, duration_ms=180_000, duplicate=False, now=None):
    cfg = db.get(EventConfig, event.id)
    state = budget.ensure_state(db, event, cfg, user.id, 1)
    return ChainContext(
        event=event, config=cfg, state=state,
        track_duration_ms=duration_ms, duplicate=duplicate,
        now=now or datetime.now(timezone.utc),
    )


def test_happy_path_passes(db, event, user):
    ctx = _ctx(db, event, user)
    assert run_chain(db, ctx) == []


def test_event_window_before_start(db, event, user):
    now = datetime.now(timezone.utc) - timedelta(hours=2)  # before start_ts
    ctx = _ctx(db, event, user, now=now)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "event_window"
    assert exc.value.status == 403


def test_event_window_after_end(db, event, user):
    now = datetime.now(timezone.utc) + timedelta(days=3)
    ctx = _ctx(db, event, user, now=now)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "event_window"


def test_latest_add_time_exceeded(db, event, user):
    event.latest_add_time = to_iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    db.commit()
    ctx = _ctx(db, event, user)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "latest_add_time"
    assert exc.value.status == 403


def test_latest_add_time_null_allows(db, event, user):
    assert event.latest_add_time is None
    ctx = _ctx(db, event, user)
    run_chain(db, ctx)  # no violation


def test_add_after_sunrise_blocks(db, event, user):
    cfg = db.get(EventConfig, event.id)
    cfg.add_after_sunrise = 1
    db.commit()
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    db.add(SunriseTime(event_id=event.id, day_index=1, sunrise_ts=to_iso(future), source="local"))
    db.commit()
    ctx = _ctx(db, event, user)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "add_after_sunrise"
    # override allowed for steps 2..7 (ANF-036)
    fired = run_chain(db, ctx, overrides={"add_after_sunrise"})
    assert fired == ["add_after_sunrise"]


def test_gaming_required_blocks(db, event, user):
    cfg = db.get(EventConfig, event.id)
    cfg.gaming_required = 1
    db.commit()
    ctx = _ctx(db, event, user)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "gaming_required"
    ctx.state.gaming_done = 1
    run_chain(db, ctx)


def test_duplicate_rejected_422(db, event, user):
    db.add(Song(event_id=event.id, spotify_track_id="dup1", title="T", artist="A", duration_ms=1000, added_by_user_id=user.id, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=0))
    db.commit()
    assert duplicate_in_playlist(db, event.id, "dup1")
    ctx = _ctx(db, event, user, duplicate=True)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "duplicate"
    assert exc.value.status == 422


def test_max_song_min_rejected_422(db, event, user):
    ctx = _ctx(db, event, user, duration_ms=(8 + 1) * 60_000)  # max_song_min = 8
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "max_song_min"
    assert exc.value.status == 422
    assert exc.value.details["duration_ms"] == 9 * 60_000


def test_budget_rejected_422_with_details(db, event, user):
    cfg = db.get(EventConfig, event.id)
    cfg.max_song_min = 20  # isolate the budget step (chain order, ANF-036)
    db.commit()
    ctx = _ctx(db, event, user, duration_ms=(10 * 60 + 1) * 1000)  # budget is 10 min
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "budget"
    assert exc.value.status == 422
    assert exc.value.details["budget_remaining_sec"] == 600


def test_chain_order_is_fixed(db, event, user):
    # multiple violations at once -> event_window fires first
    cfg = db.get(EventConfig, event.id)
    cfg.gaming_required = 1
    db.commit()
    now = datetime.now(timezone.utc) - timedelta(hours=2)
    ctx = _ctx(db, event, user, duration_ms=99 * 60_000, duplicate=True, now=now)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "event_window"  # step 1 before all others (ANF-036)


def test_event_window_not_overridable(db, event, user):
    now = datetime.now(timezone.utc) - timedelta(hours=2)
    ctx = _ctx(db, event, user, now=now)
    with pytest.raises(ChainViolation):
        run_chain(db, ctx, overrides={"event_window", "budget", "max_song_min"})


def test_privileged_add_skips_gaming_and_budget(db, event, user):
    # privileged songs carry no user state: gaming_required and budget must not fire (ANF-038)
    cfg = db.get(EventConfig, event.id)
    cfg.gaming_required = 1
    cfg.max_song_min = 20
    db.commit()
    ctx = ChainContext(
        event=event, config=cfg, state=None,
        track_duration_ms=15 * 60_000, duplicate=False,
    )
    assert run_chain(db, ctx) == []


def test_admin_override_of_gaming_and_budget(db, event, user):
    cfg = db.get(EventConfig, event.id)
    cfg.gaming_required = 1
    cfg.max_song_min = 20
    db.commit()
    ctx = _ctx(db, event, user, duration_ms=(10 * 60 + 1) * 1000)
    with pytest.raises(ChainViolation):
        run_chain(db, ctx)
    fired = run_chain(db, ctx, overrides={"gaming_required", "budget"})
    assert sorted(fired) == ["budget", "gaming_required"]
