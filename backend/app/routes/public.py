"""Public read-only endpoints (ANF-050, ANF-051, ANF-053, ANF-054). Always reachable, no session."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import AppSetting, Event, Song, User, display_name_of
from ..services import budget, stats
from ..spotify.links import LinkParseError, parse_playlist_id

router = APIRouter(prefix="/api/public", tags=["public"])


def _active_event(db: Session) -> Event | None:
    return db.execute(select(Event).where(Event.status == "active")).scalars().first()


@router.get("/status")
def public_status(db: Session = Depends(get_db)):
    event = _active_event(db)
    if event is None:
        return {"event": None, "current": None, "queue": [], "total_duration_ms": 0, "next_reset_ts": None, "playlist_url": None}
    songs = db.execute(
        select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist)
    ).scalars().all()
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    watchdog_raw = db.get(AppSetting, "watchdog_last")
    watchdog = json.loads(watchdog_raw.value) if watchdog_raw else {}
    current = None
    if watchdog.get("current_track"):
        current_song = next((s for s in songs if s.spotify_track_id == watchdog["current_track"]), None)
        if current_song:
            current = {
                "title": current_song.title,
                "artist": current_song.artist,
                "added_by": users.get(current_song.added_by_user_id) if current_song.added_by_user_id else None,
                "progress_ms": watchdog.get("progress_ms", 0),
            }
    queue = [
        {
            "position": s.position_in_playlist,
            "title": s.title,
            "artist": s.artist,
            "duration_ms": s.duration_ms,
            "added_by": users.get(s.added_by_user_id) if s.added_by_user_id else None,
        }
        for s in songs
    ]
    next_reset = budget.next_sunrise_ts(db, event.id)
    try:
        playlist_id = parse_playlist_id(event.active_playlist_id)
    except LinkParseError:
        playlist_id = event.active_playlist_id
    return {
        "event": {"id": event.id, "name": event.name, "status": event.status, "timezone": event.timezone},
        "current": current,
        "queue": queue,
        "total_duration_ms": sum(s.duration_ms for s in songs),
        "next_reset_ts": next_reset,
        "playlist_url": f"https://open.spotify.com/playlist/{playlist_id}",
    }


@router.get("/stats")
def public_stats(db: Session = Depends(get_db)):
    return stats.public_stats(db, _active_event(db))
