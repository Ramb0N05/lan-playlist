"""Statistics and export (ANF-140..143)."""

from __future__ import annotations

import csv
import io
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import ApiCallCounter, AuditLog, Event, Song, User, UserEventState, display_name_of

API_CALLS_SELECTABLE_DAYS = 14


def _event_timezone(db: Session) -> ZoneInfo | timezone:
    """WP-5 (D-083): timezone of the active event for minute buckets; UTC fallback."""
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    if event is not None and event.timezone:
        try:
            return ZoneInfo(event.timezone)
        except Exception:
            pass
    return timezone.utc


def _hour_bucket_sum(db: Session, day: str, hour: int) -> tuple[int, dict[str, int]]:
    """Sum the minute buckets of one calendar hour (0..23) of a day per family."""
    rows = db.execute(
        select(ApiCallCounter.minute, ApiCallCounter.family, func.sum(ApiCallCounter.count))
        .where(ApiCallCounter.day == day)
        .group_by(ApiCallCounter.minute, ApiCallCounter.family)
    ).all()
    lo = hour * 60
    hi = lo + 60
    total = 0
    by_family: dict[str, int] = {}
    for minute, family, count in rows:
        if lo <= minute < hi:
            total += count
            by_family[family] = by_family.get(family, 0) + count
    return total, by_family


def api_calls_hour(db: Session) -> dict:
    """WP-5 + D-460: API calls of the current and previous calendar hour (event
    timezone), each with the per-family breakdown (previous_by_family added in D-460)."""
    tz = _event_timezone(db)
    now = datetime.now(tz)
    current, current_by_family = _hour_bucket_sum(db, now.strftime("%Y-%m-%d"), now.hour)
    prev = now - timedelta(hours=1)
    previous, previous_by_family = _hour_bucket_sum(db, prev.strftime("%Y-%m-%d"), prev.hour)
    return {
        "current": current,
        "previous": previous,
        "current_by_family": current_by_family,
        "previous_by_family": previous_by_family,  # D-460
    }


def api_calls_day(db: Session, day: str | None) -> dict:
    """WP-5: per-minute API-call curve of one day (all 1440 minute points, zeros
    omitted) plus the selectable last 14 days. Raises ValueError for days outside
    the selectable range or in the future."""
    tz = _event_timezone(db)
    today = datetime.now(tz).date()
    if day is None:
        day = today.isoformat()
    try:
        parsed = date.fromisoformat(day)
    except ValueError:
        raise ValueError(f"invalid day {day!r}")
    if parsed > today or (today - parsed).days >= API_CALLS_SELECTABLE_DAYS:
        raise ValueError(f"day {day} outside the selectable range (last {API_CALLS_SELECTABLE_DAYS} days)")
    buckets: dict[int, dict[str, int]] = {}
    rows = db.execute(
        select(ApiCallCounter.minute, ApiCallCounter.family, func.sum(ApiCallCounter.count))
        .where(ApiCallCounter.day == day)
        .group_by(ApiCallCounter.minute, ApiCallCounter.family)
    ).all()
    for minute, family, count in rows:
        buckets.setdefault(minute, {})[family] = buckets.setdefault(minute, {}).get(family, 0) + count
    minutes = [
        {"minute": f"{m // 60:02d}:{m % 60:02d}", "counts": buckets.get(m, {})}
        for m in range(1440)
    ]
    days = [(today - timedelta(days=i)).isoformat() for i in range(API_CALLS_SELECTABLE_DAYS)]
    return {"day": day, "days": days, "minutes": minutes}


def live_stats(db: Session, event_id: int) -> dict:
    songs = db.execute(select(Song).where(Song.event_id == event_id)).scalars().all()
    states = db.execute(select(UserEventState).where(UserEventState.event_id == event_id)).scalars().all()
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    per_user = {}
    for s in songs:
        if s.added_by_user_id is None:
            continue
        entry = per_user.setdefault(s.added_by_user_id, {"username": users.get(s.added_by_user_id, "?"), "songs": 0, "total_ms": 0})
        entry["songs"] += 1
        entry["total_ms"] += s.duration_ms
    counter = Counter(s.title for s in songs)
    adds_per_day = Counter()
    for a in db.execute(select(AuditLog).where(AuditLog.action.in_(["song_add", "song_add_override"]))).scalars().all():
        payload = json.loads(a.payload_json)
        if payload.get("event_id") == event_id:
            adds_per_day[str(a.ts[:10])] += 1
    # B2: exactly one budget row per user - the state with the highest day_index
    # (after a sunrise reset a user has one row per day; only the latest is shown)
    latest_state: dict[int, UserEventState] = {}
    for s in states:
        current = latest_state.get(s.user_id)
        if current is None or s.day_index > current.day_index:
            latest_state[s.user_id] = s
    return {
        "event_id": event_id,
        "api_calls_hour": api_calls_hour(db),
        "total_songs": len(songs),
        "total_duration_ms": sum(s.duration_ms for s in songs),
        "per_user": list(per_user.values()),
        "top_songs": [{"title": t, "count": c} for t, c in counter.most_common(10)],
        "adds_per_day": dict(sorted(adds_per_day.items())),
        "budgets": [
            {
                "user_id": s.user_id,
                "username": users.get(s.user_id, "?"),
                "day_index": s.day_index,
                "budget_remaining_sec": s.budget_remaining_sec,
                "bonus_sec": s.bonus_sec,
                "gaming_done": bool(s.gaming_done),
                "bonus_claimed": bool(s.bonus_claimed),
            }
            for s in latest_state.values()
        ],
    }


def public_stats(db: Session, event: Event | None) -> dict:
    """General statistics without any user/budget details (ANF-051)."""
    if event is None:
        return {"event": None, "total_songs": 0, "total_duration_ms": 0, "top_songs": []}
    songs = db.execute(select(Song).where(Song.event_id == event.id)).scalars().all()
    counter = Counter(s.title for s in songs)
    return {
        "event": {"id": event.id, "name": event.name, "status": event.status, "timezone": event.timezone},
        "total_songs": len(songs),
        "total_duration_ms": sum(s.duration_ms for s in songs),
        "top_songs": [{"title": t, "count": c} for t, c in counter.most_common(5)],
    }


def export_event(db: Session, event: Event, fmt: str) -> tuple[str, str]:
    """CSV/JSON export, only allowed after end_ts (ANF-142)."""
    stats = live_stats(db, event.id)
    songs = db.execute(select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist)).scalars().all()
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    if fmt == "json":
        payload = {
            "event": {"id": event.id, "name": event.name, "start_ts": event.start_ts, "end_ts": event.end_ts, "status": event.status},
            "per_user": stats["per_user"],
            "songs": [
                {
                    "position": s.position_in_playlist,
                    "spotify_track_id": s.spotify_track_id,
                    "title": s.title,
                    "artist": s.artist,
                    "duration_ms": s.duration_ms,
                    "added_by": users.get(s.added_by_user_id) if s.added_by_user_id else "privileged",
                    "added_at": s.added_at,
                }
                for s in songs
            ],
            "adds_per_day": stats["adds_per_day"],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2), "application/json"
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["position", "spotify_track_id", "title", "artist", "duration_ms", "added_by", "added_at"])
    for s in songs:
        writer.writerow([s.position_in_playlist, s.spotify_track_id, s.title, s.artist, s.duration_ms, users.get(s.added_by_user_id) if s.added_by_user_id else "privileged", s.added_at])
    return output.getvalue(), "text/csv"
