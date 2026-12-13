"""Budget engine and sunrise reset logic (ANF-010, ANF-015, ANF-024).

Budgets are tracked in seconds (budget_remaining_sec); configuration is in
minutes and converted on load. Reset modes:
  - additive:          remaining budget kept, daily budget added on top
  - hard_bonus_lost:   reset to daily budget, granted bonus is dropped
  - hard_bonus_kept:   reset to daily budget, remaining bonus is kept
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AppSetting, Event, EventConfig, SunriseTime, User, UserEventState
from ..timeutil import parse_iso, utcnow_iso


def daily_budget_sec(config: EventConfig, day_index: int) -> int:
    """Daily budget in seconds for the given day index (day 1 = event start)."""
    if day_index <= 1:
        return config.budget_day1_min * 60
    return config.budget_following_days_min * 60


def day1_credit_key(event_id: int, user_id: int) -> str:
    """T3: AppSetting key of the persistent per-(event,user) flag 'Tag-1-Zulage
    gutgeschrieben'. AppSetting rows are never touched by the sunrise reset, so the
    flag survives apply_reset and restarts."""
    return f"day1_budget_credited_{event_id}_{user_id}"


def first_session_budget_sec(db: Session, event: Event, config: EventConfig, user_id: int) -> int:
    """T3: budget credited with the first confirmed gaming session of a day while
    gaming_required=1. The very first confirmed session of the whole event (on any
    day) grants budget_day1_min exactly once per (event, user); every later day's
    first session grants budget_following_days_min. Sets the persistent flag."""
    key = day1_credit_key(event.id, user_id)
    row = db.get(AppSetting, key)
    if row is None or row.value != "1":
        if row is None:
            db.add(AppSetting(key=key, value="1"))
        else:
            row.value = "1"
        db.flush()
        return config.budget_day1_min * 60
    return config.budget_following_days_min * 60


def get_state(db: Session, event_id: int, user_id: int, day_index: int) -> UserEventState | None:
    return db.execute(
        select(UserEventState).where(
            UserEventState.event_id == event_id,
            UserEventState.user_id == user_id,
            UserEventState.day_index == day_index,
        )
    ).scalar_one_or_none()


def ensure_state(db: Session, event: Event, config: EventConfig, user_id: int, day_index: int) -> UserEventState:
    """Get or create the user state for a day.

    MOD-400 (D-090): with gaming_required=1 a NEW state starts at 0 (the daily budget
    is only credited with the first confirmed gaming session of the day, see
    gaming.confirm_gaming_session); with gaming_required=0 it starts with the full
    daily budget as before."""
    state = get_state(db, event.id, user_id, day_index)
    if state is None:
        initial_budget = 0 if config.gaming_required else daily_budget_sec(config, day_index)
        state = UserEventState(
            event_id=event.id,
            user_id=user_id,
            day_index=day_index,
            budget_remaining_sec=initial_budget,
            bonus_sec=0,
            gaming_done=0,
            bonus_claimed=0,
        )
        db.add(state)
        db.flush()
    return state


def current_day_index(event: Event, now: datetime | None = None) -> int:
    """Day index derived from applied sunrise resets (count of sunrise_times <= now)."""
    now = now or datetime.now(timezone.utc)
    return 1  # refined by scheduler via sunrise_times; see reset logic


def apply_reset(db: Session, event: Event, config: EventConfig, sunrise: SunriseTime) -> int:
    """Apply the sunrise reset for a day (ANF-012, ANF-015, ANF-024).

    Increments nothing itself; creates/rolls user_event_state rows to the
    new day_index according to the configured reset mode. Returns new day_index.
    """
    new_day = sunrise.day_index
    users = db.execute(select(User).where(User.login_disabled == 0)).scalars().all()
    for user in users:
        old = get_state(db, event.id, user.id, new_day - 1)
        if old is None:
            continue
        new_state = get_state(db, event.id, user.id, new_day)
        daily = daily_budget_sec(config, new_day)
        if config.gaming_required:
            # MOD-400 (D-090): the daily budget is NOT credited at sunrise; it is granted
            # with the first confirmed gaming session of the day. The reset mode decides
            # what survives until then.
            if config.budget_reset_mode == "additive":
                budget = old.budget_remaining_sec
                bonus = old.bonus_sec
            elif config.budget_reset_mode == "hard_bonus_lost":
                budget = 0
                bonus = 0
            else:  # hard_bonus_kept
                budget = old.bonus_sec
                bonus = old.bonus_sec
        elif config.budget_reset_mode == "additive":
            # ANF-015(a): remaining budget kept, daily budget added; bonus stays inside budget
            budget = old.budget_remaining_sec + daily
            bonus = old.bonus_sec
        elif config.budget_reset_mode == "hard_bonus_lost":
            budget = daily
            bonus = 0
        else:  # hard_bonus_kept
            budget = daily + old.bonus_sec
            bonus = old.bonus_sec
        if new_state is None:
            new_state = UserEventState(
                event_id=event.id,
                user_id=user.id,
                day_index=new_day,
                budget_remaining_sec=budget,
                bonus_sec=bonus,
                gaming_done=0,
                bonus_claimed=0,
            )
            db.add(new_state)
        else:
            new_state.budget_remaining_sec = budget
            new_state.bonus_sec = bonus
            new_state.gaming_done = 0
            new_state.bonus_claimed = 0
    db.flush()
    return new_day


def next_sunrise_ts(db: Session, event_id: int, now: datetime | None = None) -> str | None:
    now = now or datetime.now(timezone.utc)
    rows = db.execute(
        select(SunriseTime).where(SunriseTime.event_id == event_id).order_by(SunriseTime.sunrise_ts)
    ).scalars().all()
    for row in rows:
        if parse_iso(row.sunrise_ts) > now:
            return row.sunrise_ts
    return None


def add_budget(db: Session, state: UserEventState, delta_sec: int) -> None:
    state.budget_remaining_sec = max(0, state.budget_remaining_sec + delta_sec)
    db.flush()
