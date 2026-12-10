"""Budget engine and reset mode tests (ANF-010, ANF-015, ANF-024)."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import SunriseTime, UserEventState
from app.services import budget
from app.timeutil import to_iso


def _state(db, event, user, day=1):
    return budget.ensure_state(db, event, db.get(__import__("app.models", fromlist=["EventConfig"]).EventConfig, event.id), user.id, day)


def test_day1_budget(db, event, user):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    state = budget.ensure_state(db, event, cfg, user.id, 1)
    assert state.budget_remaining_sec == 10 * 60  # ANF-010: budget_day1_min*60


def test_following_day_budget(db, event, user):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    state = budget.ensure_state(db, event, cfg, user.id, 2)
    assert state.budget_remaining_sec == 5 * 60


def test_reset_additive_keeps_remainder(db, event, user):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    day1 = budget.ensure_state(db, event, cfg, user.id, 1)
    day1.budget_remaining_sec = 120  # 2 min left
    day1.bonus_sec = 60
    db.commit()
    sunrise = SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(datetime.now(timezone.utc)), source="local")
    db.add(sunrise)
    db.commit()
    budget.apply_reset(db, event, cfg, sunrise)
    day2 = db.execute(select(UserEventState).where(UserEventState.event_id == event.id, UserEventState.user_id == user.id, UserEventState.day_index == 2)).scalar_one()
    assert day2.budget_remaining_sec == 120 + 5 * 60  # additive keeps remainder
    assert day2.gaming_done == 0 and day2.bonus_claimed == 0  # ANF-024


def test_reset_hard_bonus_lost(db, event, user):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    cfg.budget_reset_mode = "hard_bonus_lost"
    day1 = budget.ensure_state(db, event, cfg, user.id, 1)
    day1.budget_remaining_sec = 120
    day1.bonus_sec = 60
    db.commit()
    sunrise = SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(datetime.now(timezone.utc)), source="local")
    db.add(sunrise)
    db.commit()
    budget.apply_reset(db, event, cfg, sunrise)
    day2 = db.execute(select(UserEventState).where(UserEventState.event_id == event.id, UserEventState.user_id == user.id, UserEventState.day_index == 2)).scalar_one()
    assert day2.budget_remaining_sec == 5 * 60
    assert day2.bonus_sec == 0


def test_reset_hard_bonus_kept(db, event, user):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    cfg.budget_reset_mode = "hard_bonus_kept"
    day1 = budget.ensure_state(db, event, cfg, user.id, 1)
    day1.budget_remaining_sec = 120
    day1.bonus_sec = 60
    db.commit()
    sunrise = SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(datetime.now(timezone.utc)), source="local")
    db.add(sunrise)
    db.commit()
    budget.apply_reset(db, event, cfg, sunrise)
    day2 = db.execute(select(UserEventState).where(UserEventState.event_id == event.id, UserEventState.user_id == user.id, UserEventState.day_index == 2)).scalar_one()
    assert day2.budget_remaining_sec == 5 * 60 + 60
    assert day2.bonus_sec == 60
