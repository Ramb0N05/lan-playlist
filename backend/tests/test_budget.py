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
    sunrise = SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(datetime.now(timezone.utc)), source="sunrise")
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
    sunrise = SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(datetime.now(timezone.utc)), source="sunrise")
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
    sunrise = SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(datetime.now(timezone.utc)), source="sunrise")
    db.add(sunrise)
    db.commit()
    budget.apply_reset(db, event, cfg, sunrise)
    day2 = db.execute(select(UserEventState).where(UserEventState.event_id == event.id, UserEventState.user_id == user.id, UserEventState.day_index == 2)).scalar_one()
    assert day2.budget_remaining_sec == 5 * 60 + 60
    assert day2.bonus_sec == 60


# --- MOD-400 (D-090): gaming_required=1 -> daily budget only with the first confirmed session ---


def _gaming_cfg(db, event, mode="additive"):
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    cfg.gaming_required = 1
    cfg.budget_reset_mode = mode
    db.commit()
    return cfg


def test_ensure_state_day1_zero_budget_when_gaming_required(db, event, user):
    cfg = _gaming_cfg(db, event)
    state = budget.ensure_state(db, event, cfg, user.id, 1)
    assert state.budget_remaining_sec == 0  # no credit before the first gaming session
    assert state.bonus_sec == 0


def test_first_gaming_session_credits_daily_budget_once(db, event, user):
    from app.services import gaming

    cfg = _gaming_cfg(db, event)
    result = gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
    state = budget.get_state(db, event.id, user.id, 1)
    assert state.gaming_done == 1
    assert state.budget_remaining_sec == 10 * 60  # budget_day1_min, credited exactly once
    assert result["confirmed"][0]["gaming_done"] is True
    # second confirmation the same day: no double credit
    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
    assert budget.get_state(db, event.id, user.id, 1).budget_remaining_sec == 10 * 60


def test_bonus_in_same_call_does_not_double_credit(db, event, user):
    from app.services import gaming

    cfg = _gaming_cfg(db, event)
    gaming.confirm_gaming_session(db, event, cfg, [user.id], 3, actor=user)  # bonus 3 min in range 2..5
    state = budget.get_state(db, event.id, user.id, 1)
    assert state.budget_remaining_sec == 10 * 60 + 3 * 60  # daily budget once + bonus
    assert state.bonus_sec == 3 * 60 and state.bonus_claimed == 1


def test_reset_with_gaming_required_carries_per_mode(db, event, user):
    """No daily credit at sunrise; the reset mode decides the carried-over value."""
    from app.models import AppSetting
    from app.services import gaming

    for mode, expected_budget, expected_bonus in (
        ("additive", 120, 60),
        ("hard_bonus_lost", 0, 0),
        ("hard_bonus_kept", 60, 60),
    ):
        cfg = _gaming_cfg(db, event, mode)
        day1 = budget.ensure_state(db, event, cfg, user.id, 1)
        # simulate a day-1 state as if a session had been confirmed and partially spent
        # (T3: the day-1 allowance flag is set, so day 2 credits the following-days budget)
        day1.budget_remaining_sec = 120
        day1.bonus_sec = 60
        day1.gaming_done = 1
        flag = db.get(AppSetting, budget.day1_credit_key(event.id, user.id))
        if flag is None:
            db.add(AppSetting(key=budget.day1_credit_key(event.id, user.id), value="1"))
        else:
            flag.value = "1"
        db.commit()
        sunrise = SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(datetime.now(timezone.utc)), source="sunrise")
        db.add(sunrise)
        db.commit()
        budget.apply_reset(db, event, cfg, sunrise)
        # apply_due_resets would persist this; gaming reads the day index from it
        row = db.get(AppSetting, f"sunrise_applied_{event.id}")
        if row is None:
            db.add(AppSetting(key=f"sunrise_applied_{event.id}", value="2"))
        else:
            row.value = "2"
        db.commit()
        day2 = db.execute(select(UserEventState).where(UserEventState.event_id == event.id, UserEventState.user_id == user.id, UserEventState.day_index == 2)).scalar_one()
        assert day2.budget_remaining_sec == expected_budget, mode
        assert day2.bonus_sec == expected_bonus, mode
        assert day2.gaming_done == 0 and day2.bonus_claimed == 0
        # day without a gaming session: value unchanged (no credit at all)
        # first session of day 2 now credits the following-days budget (flag already set)
        gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
        day2 = budget.get_state(db, event.id, user.id, 2)
        assert day2.budget_remaining_sec == expected_budget + 5 * 60, mode
        # T3: the day-1 flag is untouched by the sunrise reset
        assert db.get(AppSetting, budget.day1_credit_key(event.id, user.id)).value == "1"
        # cleanup for the next mode iteration
        db.execute(__import__("sqlalchemy").delete(SunriseTime).where(SunriseTime.event_id == event.id, SunriseTime.day_index == 2))
        db.execute(__import__("sqlalchemy").delete(UserEventState).where(UserEventState.event_id == event.id, UserEventState.day_index == 2))
        db.commit()


def test_gaming_required_zero_unchanged(db, event, user):
    """gaming_required=0 keeps the old behavior: full budget at ensure_state and at reset."""
    from app.models import EventConfig

    cfg = db.get(EventConfig, event.id)
    assert cfg.gaming_required == 0
    state = budget.ensure_state(db, event, cfg, user.id, 1)
    assert state.budget_remaining_sec == 10 * 60
    from app.services import gaming

    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
    assert budget.get_state(db, event.id, user.id, 1).budget_remaining_sec == 10 * 60  # no extra credit


# --- T3: "Budget Tag 1" is granted once per (event, user) with the first confirmed
# --- gaming session of the whole event, on any day (not tied to day_index) ---


def _set_day(db, event, day: int) -> None:
    from app.models import AppSetting

    row = db.get(AppSetting, f"sunrise_applied_{event.id}")
    if row is None:
        db.add(AppSetting(key=f"sunrise_applied_{event.id}", value=str(day)))
    else:
        row.value = str(day)
    db.commit()


def _reset_to_day(db, event, cfg, day: int) -> None:
    sunrise = SunriseTime(event_id=event.id, day_index=day, sunrise_ts=to_iso(datetime.now(timezone.utc)), source="sunrise")
    db.add(sunrise)
    db.commit()
    budget.apply_reset(db, event, cfg, sunrise)
    _set_day(db, event, day)


def test_t3_first_session_on_day2_gets_day1_budget(db, event, user):
    """First confirmed session of the event happens on day 2 -> budget_day1_min."""
    from app.services import gaming

    cfg = _gaming_cfg(db, event)
    _set_day(db, event, 2)  # event is already on day 2, no session yet
    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
    state = budget.get_state(db, event.id, user.id, 2)
    assert state.budget_remaining_sec == 10 * 60  # budget_day1_min, not following-days
    # second session on day 2: no further credit
    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
    assert budget.get_state(db, event.id, user.id, 2).budget_remaining_sec == 10 * 60


def test_t3_day3_after_day2_first_session_gets_following_budget(db, event, user):
    """First session on day 2 -> day-1 budget; first session on day 3 -> following."""
    from app.services import gaming

    cfg = _gaming_cfg(db, event)
    _set_day(db, event, 2)
    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
    assert budget.get_state(db, event.id, user.id, 2).budget_remaining_sec == 10 * 60
    _reset_to_day(db, event, cfg, 3)  # day 3: additive reset carries the 600 over, no new credit
    assert budget.get_state(db, event.id, user.id, 3).budget_remaining_sec == 10 * 60
    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
    assert budget.get_state(db, event.id, user.id, 3).budget_remaining_sec == 10 * 60 + 5 * 60  # following days on top


def test_t3_first_session_day1_then_day2_gets_following(db, event, user):
    """First session on day 1 -> budget_day1_min; first session on day 2 -> following."""
    from app.services import gaming

    cfg = _gaming_cfg(db, event)
    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)  # day 1
    assert budget.get_state(db, event.id, user.id, 1).budget_remaining_sec == 10 * 60
    _reset_to_day(db, event, cfg, 2)  # additive carries the 600 over
    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)  # day 2
    assert budget.get_state(db, event.id, user.id, 2).budget_remaining_sec == 10 * 60 + 5 * 60


def test_t3_day1_flag_survives_apply_reset(db, event, user):
    """The persistent per-(event,user) flag is not reset by the sunrise reset."""
    from app.models import AppSetting
    from app.services import gaming

    cfg = _gaming_cfg(db, event)
    assert db.get(AppSetting, budget.day1_credit_key(event.id, user.id)) is None
    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
    assert db.get(AppSetting, budget.day1_credit_key(event.id, user.id)).value == "1"
    _reset_to_day(db, event, cfg, 2)
    # flag still set after the reset; day-2 session therefore gets the following-days budget
    assert db.get(AppSetting, budget.day1_credit_key(event.id, user.id)).value == "1"
    gaming.confirm_gaming_session(db, event, cfg, [user.id], None, actor=user)
    assert budget.get_state(db, event.id, user.id, 2).budget_remaining_sec == 10 * 60 + 5 * 60


def test_b2_live_stats_budgets_one_row_per_user_highest_day(db, event, user):
    """B2: live_stats budgets contain exactly one entry per user - the state with
    the highest day_index (day-1 and day-2 rows both exist after a sunrise reset)."""
    from app.models import EventConfig
    from app.services import stats

    cfg = db.get(EventConfig, event.id)
    s1 = budget.ensure_state(db, event, cfg, user.id, 1)
    s1.budget_remaining_sec = 111
    s2 = budget.ensure_state(db, event, cfg, user.id, 2)
    s2.budget_remaining_sec = 222
    db.commit()
    live = stats.live_stats(db, event.id)
    rows = [b for b in live["budgets"] if b["user_id"] == user.id]
    assert len(rows) == 1, f"expected exactly one budget row for the user, got {rows}"
    assert rows[0]["day_index"] == 2 and rows[0]["budget_remaining_sec"] == 222, rows[0]
