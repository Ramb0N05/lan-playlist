"""Submission validation chain (ANF-036).

Order is fixed and each step is individually overridable by admin /
playlist_manager (ANF-034):
  1. event window active            (ANF-005)        -> 403
  2. add_after_sunrise satisfied    (ANF-016)        -> 403  (overridable)
  3. latest_add_time not exceeded   (ANF-002)        -> 403  (overridable)
  4. gaming_required satisfied      (ANF-020)        -> 403  (overridable)
  5. duplicate rule                 (ANF-035)        -> 422  (overridable)
  6. max_song_min                   (ANF-011)        -> 422  (overridable)
  7. budget fits                    (ANF-033)        -> 422  (overridable)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Event, EventConfig, Song, SunriseTime, UserEventState
from ..timeutil import parse_iso_or_none


class ChainViolation(Exception):
    def __init__(self, step: str, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.step = step
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass
class ChainContext:
    event: Event
    config: EventConfig
    state: UserEventState | None
    track_duration_ms: int
    duplicate: bool
    privileged: bool = False  # privileged songs bypass the config-gated steps (ANF-038)
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def _check_event_window(ctx: ChainContext) -> None:
    now = ctx.now
    # B6: blank ISO fields count as unset and never raise (empty string must not 500)
    start = parse_iso_or_none(ctx.event.start_ts)
    end = parse_iso_or_none(ctx.event.end_ts)
    if (start is not None and now < start) or (end is not None and now > end):
        raise ChainViolation("event_window", 403, "event_window", "Zugabe nur innerhalb des Veranstaltungs-Zeitraums möglich (ANF-005)")


def _check_add_after_sunrise(ctx: ChainContext, db: Session) -> None:
    if not ctx.config.add_after_sunrise:
        return
    # earliest allowed add time = today's sunrise for the current day_index
    day_index = ctx.state.day_index if ctx.state else 1
    row = db.execute(
        select(SunriseTime).where(SunriseTime.event_id == ctx.event.id, SunriseTime.day_index == day_index)
    ).scalar_one_or_none()
    if row is None:
        return  # no sunrise computed yet -> window rule cannot apply
    sunrise = parse_iso_or_none(row.sunrise_ts)
    if sunrise is None:
        return  # B6: blank sunrise counts as unset
    if ctx.now < sunrise:
        raise ChainViolation(
            "add_after_sunrise", 403, "add_after_sunrise",
            "Zugaben sind erst ab Sonnenaufgang möglich (ANF-016)",
            {"sunrise_ts": row.sunrise_ts},
        )


def _check_latest_add_time(ctx: ChainContext) -> None:
    # B6: None AND empty/whitespace strings count as unset (previously '' -> 500)
    latest = parse_iso_or_none(ctx.event.latest_add_time)
    if latest is None:
        return
    if ctx.now > latest:
        raise ChainViolation(
            "latest_add_time", 403, "latest_add_time",
            "Der späteste Zugabetermin ist überschritten (ANF-002)",
            {"latest_add_time": ctx.event.latest_add_time},
        )


def _check_gaming_required(ctx: ChainContext) -> None:
    if not ctx.config.gaming_required:
        return
    if ctx.state is None:
        return  # privileged songs carry no user state -> no gaming requirement
    if not ctx.state.gaming_done:
        raise ChainViolation(
            "gaming_required", 403, "gaming_required",
            "Gaming-Session für heute bestätigen lassen, bevor Songs hinzugefügt werden (ANF-020)",
        )


def _check_duplicate(ctx: ChainContext) -> None:
    if ctx.duplicate:
        raise ChainViolation(
            "duplicate", 422, "duplicate",
            "Dieser Song ist bereits in der aktiven Playlist (ANF-035)",
        )


def _check_max_song_length(ctx: ChainContext) -> None:
    if ctx.track_duration_ms > ctx.config.max_song_min * 60_000:
        raise ChainViolation(
            "max_song_min", 422, "max_song_min",
            f"Song ist länger als die Obergrenze von {ctx.config.max_song_min} Minuten (ANF-011)",
            {"duration_ms": ctx.track_duration_ms, "max_ms": ctx.config.max_song_min * 60_000},
        )


def _check_budget(ctx: ChainContext) -> None:
    if ctx.state is None:
        return  # privileged adds carry no user state
    if ctx.track_duration_ms > ctx.state.budget_remaining_sec * 1000:
        raise ChainViolation(
            "budget", 422, "budget",
            "Song passt nicht ins Restbudget (ANF-033)",
            {
                "duration_ms": ctx.track_duration_ms,
                "budget_remaining_sec": ctx.state.budget_remaining_sec,
            },
        )


# Ordered chain; steps 2..7 are individually overridable (ANF-036)
CHAIN_STEPS = [
    ("event_window", _check_event_window, False),
    ("add_after_sunrise", _check_add_after_sunrise, True),
    ("latest_add_time", _check_latest_add_time, True),
    ("gaming_required", _check_gaming_required, True),
    ("duplicate", _check_duplicate, True),
    ("max_song_min", _check_max_song_length, True),
    ("budget", _check_budget, True),
]


def run_chain(db: Session, ctx: ChainContext, overrides: set[str] | None = None) -> list[str]:
    """Run the validation chain; returns the list of overridden steps that fired.

    Raises ChainViolation on the first non-overridden failing step.
    """
    overrides = overrides or set()
    fired: list[str] = []
    for name, check, overridable in CHAIN_STEPS:
        # privileged songs are exempt from the user-budget/config-gated steps, but
        # duplicates and max_song_min still apply (duplicates stay overridable)
        if ctx.privileged and name in ("add_after_sunrise", "latest_add_time", "gaming_required", "budget"):
            continue
        try:
            if name == "add_after_sunrise":
                check(ctx, db)
            else:
                check(ctx)
        except ChainViolation as exc:
            if overridable and name in overrides:
                fired.append(name)
                continue
            raise
    return fired


def duplicate_in_playlist(db: Session, event_id: int, spotify_track_id: str) -> bool:
    # B4: removed songs (removed_at set) are not in the active playlist anymore and
    # do not count as duplicates - their row is re-activated by the re-add endpoint
    return db.execute(
        select(Song.id).where(Song.event_id == event_id, Song.spotify_track_id == spotify_track_id, Song.removed_at.is_(None))
    ).first() is not None
