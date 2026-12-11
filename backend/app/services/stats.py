"""Statistics and export (ANF-140..143)."""

from __future__ import annotations

import csv
import io
import json
from collections import Counter

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import AuditLog, Event, Song, User, UserEventState, display_name_of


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
    return {
        "event_id": event_id,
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
            for s in states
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
