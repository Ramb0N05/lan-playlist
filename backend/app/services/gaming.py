"""Gaming session confirmation and bonus grants (ANF-020..025)."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Event, EventConfig, User, UserEventState
from . import audit, budget


class GamingError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def confirm_gaming_session(
    db: Session,
    event: Event,
    config: EventConfig,
    user_ids: list[int],
    bonus_min: int | None,
    actor: User,
) -> dict:
    """Confirm a gaming session for the selected users (ANF-021..023, ANF-025)."""
    if not user_ids:
        raise GamingError(422, "no_users", "Keine Nutzer ausgewählt")
    day_index = _current_day_index(db, event)
    if bonus_min is not None:
        if bonus_min < config.bonus_min_min or bonus_min > config.bonus_max_min:
            raise GamingError(
                422, "bonus_out_of_range",
                f"Bonus muss zwischen {config.bonus_min_min} und {config.bonus_max_min} Minuten liegen (ANF-022)",
            )
    results = []
    for uid in user_ids:
        user = db.get(User, uid)
        if user is None:
            continue
        state = budget.ensure_state(db, event, config, uid, day_index)
        first_session_today = state.gaming_done == 0
        state.gaming_done = 1
        if first_session_today and config.gaming_required:
            # MOD-400 (D-090) + T3: the daily budget is credited exactly once per day -
            # with the first confirmed gaming session of the day (gaming_done 0 -> 1).
            # T3: the amount no longer depends on the day index but on the persistent
            # per-(event,user) flag - the first confirmed session of the whole event
            # grants budget_day1_min, later days grant budget_following_days_min.
            state.budget_remaining_sec += budget.first_session_budget_sec(db, event, config, uid)
        bonus_granted = False
        if bonus_min is not None:
            if state.bonus_claimed >= config.bonus_per_day:
                # ANF-023: second bonus grant same user same day -> 422
                raise GamingError(422, "bonus_already_claimed", f"Nutzer {user.username} hat heute bereits einen Bonus erhalten (ANF-023)")
            state.bonus_claimed = 1
            state.bonus_sec += bonus_min * 60
            state.budget_remaining_sec += bonus_min * 60
            bonus_granted = True
            audit.log_action(
                db, "bonus_grant",
                {"event_id": event.id, "user_id": uid, "bonus_min": bonus_min, "day_index": day_index},
                actor_user_id=actor.id,
            )
        results.append({"user_id": uid, "username": user.username, "gaming_done": True, "bonus_granted": bonus_granted})
    audit.log_action(
        db, "gaming_session_confirmed",
        {"event_id": event.id, "user_ids": user_ids, "bonus_min": bonus_min, "day_index": day_index},
        actor_user_id=actor.id,
    )
    db.commit()
    return {"confirmed": results}


def _current_day_index(db: Session, event: Event) -> int:
    from ..models import AppSetting

    row = db.get(AppSetting, f"sunrise_applied_{event.id}")
    applied = int(row.value) if row and row.value else 0
    return max(1, applied + 1 if applied == 0 else applied) if applied else 1
