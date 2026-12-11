"""Public read-only endpoints (ANF-050, ANF-051, ANF-053, ANF-054). Always reachable, no session."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import AppSetting, Event, Role, Song, TrackCache, User, display_name_of
from ..services import budget, stats
from ..spotify.links import LinkParseError, parse_playlist_id
from ..timeutil import utcnow_iso

router = APIRouter(prefix="/api/public", tags=["public"])


def _active_event(db: Session) -> Event | None:
    return db.execute(select(Event).where(Event.status == "active")).scalars().first()


@router.get("/status")
async def public_status(db: Session = Depends(get_db)):
    event = _active_event(db)
    if event is None:
        from ..version import get_version

        return {"event": None, "current": None, "queue": [], "total_duration_ms": 0, "next_reset_ts": None, "playlist_url": None, "server_version": get_version()}
    songs = db.execute(
        select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist, Song.id)
    ).scalars().all()
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    roles_map = {u.id: u.role for u in db.execute(select(User)).scalars().all()}
    try:
        default_role = db.execute(select(Role).where(Role.is_default == 1)).scalar_one_or_none()
        default_role_name = default_role.name if default_role else "user"
    except Exception:
        default_role_name = "user"
    # keep positions consistent on read
    from ..services.playlist import renumber_positions

    renumber_positions(db, event.id)
    db.commit()
    cfg = db.get(__import__("app.models", fromlist=["EventConfig"]).EventConfig, event.id)
    covers = {c.spotify_track_id: c.cover_url for c in db.execute(select(TrackCache)).scalars().all()}
    watchdog_raw = db.get(AppSetting, "watchdog_last")
    watchdog = json.loads(watchdog_raw.value) if watchdog_raw else {}
    current = None
    if watchdog.get("current_track"):
        current_song = next((s for s in songs if s.spotify_track_id == watchdog["current_track"]), None)
        if current_song is None:
            # fall back to the track cache; if still unknown, fetch metadata via the Spotify API
            cache = db.get(TrackCache, watchdog["current_track"])
            if cache is None:
                from ..services.playback import get_valid_token
                from ..spotify.client import SpotifyClient

                token = await get_valid_token(db, "admin")
                if token:
                    try:
                        data = await SpotifyClient().get_track(watchdog["current_track"], token)
                        images = (data.get("album") or {}).get("images") or []
                        cache = TrackCache(
                            spotify_track_id=watchdog["current_track"],
                            title=data["name"],
                            artist=", ".join(a["name"] for a in data.get("artists", [])),
                            duration_ms=data["duration_ms"],
                            cover_url=images[-1]["url"] if images else None,
                            fetched_at=utcnow_iso(),
                        )
                        db.add(cache)
                        db.commit()
                    except Exception:
                        pass
            if cache is not None:
                current = {
                    "title": cache.title,
                    "artist": cache.artist,
                    "spotify_track_id": cache.spotify_track_id,
                    "position": 0,
                    "duration_ms": cache.duration_ms,
                    "added_by": None,
                    "progress_ms": watchdog.get("progress_ms", 0),
                    "cover_url": cache.cover_url,
                }
        if current_song:
            current = {
                "title": current_song.title,
                "artist": current_song.artist,
                "spotify_track_id": current_song.spotify_track_id,
                "position": current_song.position_in_playlist,
                "duration_ms": current_song.duration_ms,
                "added_by": users.get(current_song.added_by_user_id) if current_song.added_by_user_id else None,
                "progress_ms": watchdog.get("progress_ms", 0),
                "cover_url": covers.get(current_song.spotify_track_id),
            }
    queue = [
        {
            "position": s.position_in_playlist,
            "title": s.title,
            "artist": s.artist,
            "duration_ms": s.duration_ms,
            "spotify_track_id": s.spotify_track_id,
            "added_by": users.get(s.added_by_user_id) if s.added_by_user_id else None,
            "added_by_role": roles_map.get(s.added_by_user_id) if s.added_by_user_id else None,
            "privileged": s.added_by_user_id is None,
            "cover_url": covers.get(s.spotify_track_id),
        }
        for s in songs
    ]
    from ..version import get_version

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
        "default_role": default_role_name,
        "current_track_id": watchdog.get("current_track"),
        "volume_percent": watchdog.get("volume_percent"),
        "active_device_name": watchdog.get("active_device_name"),
        "foreign_context": bool(watchdog.get("foreign_context")),
        "sunrise_source": cfg.sunrise_source if cfg else "api",
        "server_version": get_version(),
    }


@router.get("/stats")
def public_stats(db: Session = Depends(get_db)):
    return stats.public_stats(db, _active_event(db))


@router.get("/stats/charts")
def public_stats_charts(db: Session = Depends(get_db)):
    """Aggregate chart data for the public page: songs per user (no budgets) and adds per day."""
    from collections import Counter

    event = _active_event(db)
    if event is None:
        return {"per_user": [], "adds_per_day": []}
    songs = db.execute(select(Song).where(Song.event_id == event.id)).scalars().all()
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    per_user = Counter()
    minutes = {}
    for s in songs:
        if s.added_by_user_id is None:
            continue
        name = users.get(s.added_by_user_id, "?")
        per_user[name] += 1
        minutes[name] = minutes.get(name, 0) + s.duration_ms // 60000
    from ..models import AuditLog

    adds = Counter()
    for a in db.execute(select(AuditLog).where(AuditLog.action.in_(["song_add", "song_add_override"]))).scalars().all():
        payload = json.loads(a.payload_json)
        if payload.get("event_id") == event.id:
            adds[a.ts[:10]] += 1
    return {
        "per_user": [{"name": n, "songs": c, "minutes": minutes.get(n, 0)} for n, c in per_user.most_common()],
        "adds_per_day": [{"day": d, "count": c} for d, c in sorted(adds.items())],
    }
