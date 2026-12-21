"""User self-service routes (ANF-060..062)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import require_any_user
from ..db import get_db
from ..models import Event, EventConfig, Song, User, display_name_of
from ..services import budget
from ..services.playlist import PlaylistError, add_song, large_cover_url, remove_song_async, resolve_track_id
from ..spotify.client import SpotifyClient, SpotifyError

router = APIRouter(prefix="/api/me", tags=["me"])


def _active_event(db: Session) -> Event | None:
    return db.execute(select(Event).where(Event.status == "active")).scalars().first()


def _spotify_client() -> SpotifyClient:
    return SpotifyClient()


@router.get("/overview")
def my_overview(user: User = Depends(require_any_user), db: Session = Depends(get_db)):
    event = _active_event(db)
    if event is None:
        return {"event": None}
    config = db.get(EventConfig, event.id)
    day_index = 1
    from ..models import AppSetting

    row = db.get(AppSetting, f"sunrise_applied_{event.id}")
    if row and row.value:
        day_index = max(1, int(row.value))
    state = budget.ensure_state(db, event, config, user.id, day_index) if config else None
    songs = db.execute(
        select(Song).where(Song.event_id == event.id, Song.added_by_user_id == user.id).order_by(Song.position_in_playlist)
    ).scalars().all()
    # R5/B4: own removed songs are listed too (active first by position, removed appended
    # at the end ordered by removed_at) - same shape as the public queue
    active_songs = [s for s in songs if s.removed_at is None]
    removed_songs = sorted((s for s in songs if s.removed_at is not None), key=lambda s: s.removed_at or "")
    songs = [*active_songs, *removed_songs]
    from ..services.playlist import song_played

    # block 2: covers from the TrackCache (same pattern as the admin playlist view)
    from ..models import Role, TrackCache

    caches = {c.spotify_track_id: c for c in db.execute(select(TrackCache)).scalars().all()}
    # D-458: role fields for the song detail dialog opened from "Meine Songs" (DB-only)
    role_display_names = {r.name: r.display_name for r in db.execute(select(Role)).scalars().all()}
    default_role = db.execute(select(Role).where(Role.is_default == 1)).scalar_one_or_none()
    default_role_name = default_role.name if default_role else "user"
    return {
        "event": {"id": event.id, "name": event.name, "timezone": event.timezone},
        "day_index": day_index,
        "budget_remaining_sec": state.budget_remaining_sec if state else 0,
        "gaming_done": bool(state.gaming_done) if state else False,
        "bonus_claimed": bool(state.bonus_claimed) if state else False,
        "next_reset_ts": budget.next_sunrise_ts(db, event.id),
        "songs": [
            {
                "id": s.id,
                "title": s.title,
                "artist": s.artist,
                "duration_ms": s.duration_ms,
                "position": s.position_in_playlist if s.removed_at is None else None,  # R5/B4: removed -> no position
                "removed": s.removed_at is not None,  # R5/B4
                "removed_at": s.removed_at,  # R5/B4
                "removable": not song_played(db, s),
                "cover_url": caches[s.spotify_track_id].cover_url if s.spotify_track_id in caches else None,
                "cover_url_300": caches[s.spotify_track_id].cover_url_300 if s.spotify_track_id in caches else None,  # D-458
                "cover_url_large": large_cover_url(caches[s.spotify_track_id]) if s.spotify_track_id in caches else None,  # D-513
                "added_at": s.added_at,  # E6: timestamp shown on the queue-style cards
                "spotify_track_id": s.spotify_track_id,  # D-453: waveform lookup key
                # D-458: user/role fields for the detail dialog badge logic
                "added_by": display_name_of(user),
                "added_by_role": user.role,
                "added_by_role_display_name": role_display_names.get(user.role),
                "default_role": default_role_name,
            }
            for s in songs
        ],
    }


@router.put("/profile")
def update_profile(payload: dict, user: User = Depends(require_any_user), db: Session = Depends(get_db)):
    """User sets their own display name (fallback to username if empty)."""
    from ..models import display_name_of

    user.display_name = (payload.get("display_name") or "").strip() or None
    db.commit()
    return {"display_name": display_name_of(user)}


# D-622/THEME-2: the per-user theme is the plugin id of an enabled theme plugin
# (theme-light|theme-dark|theme-black); the fallback is theme-dark
DEFAULT_THEME = "theme-dark"


def valid_theme_ids() -> set:
    """D-622: ids of all enabled theme plugins (builtin + installed), fallback theme-dark."""
    from ..plugins.admin_routes import get_storage

    try:
        ids = {
            pkg["id"]
            for pkg in get_storage().list_packages()
            if pkg.get("kind") == "theme" and pkg.get("enabled", True)
        }
    except Exception:
        ids = set()
    ids.add(DEFAULT_THEME)
    return ids


@router.put("/theme")
def update_theme(payload: dict, user: User = Depends(require_any_user), db: Session = Depends(get_db)):
    """D-452 + D-622: user sets their own theme (plugin id of an enabled theme plugin);
    anything else is a 422."""
    theme = payload.get("theme")
    if theme not in valid_theme_ids():
        raise HTTPException(422, {"error": {"code": "bad_theme", "message": "unbekanntes oder deaktiviertes Theme"}})
    user.theme = theme
    db.commit()
    return {"theme": user.theme}


@router.put("/features-visible")
def update_features_visible(payload: dict, user: User = Depends(require_any_user), db: Session = Depends(get_db)):
    """D-603: user toggles the feature-group icons on the queue/my-songs cards; persisted
    per user (analog to the theme, D-452), so the state survives across devices."""
    value = payload.get("features_visible")
    if not isinstance(value, bool):
        raise HTTPException(422, {"error": {"code": "bad_value", "message": "features_visible muss true oder false sein"}})
    user.features_visible = 1 if value else 0
    db.commit()
    return {"features_visible": value}


@router.get("/songs")
def my_songs(user: User = Depends(require_any_user), db: Session = Depends(get_db)):
    event = _active_event(db)
    if event is None:
        return {"songs": []}
    songs = db.execute(
        select(Song).where(Song.event_id == event.id, Song.added_by_user_id == user.id).order_by(Song.position_in_playlist)
    ).scalars().all()
    return {"songs": [{"id": s.id, "title": s.title, "artist": s.artist, "duration_ms": s.duration_ms, "position": s.position_in_playlist} for s in songs]}


@router.post("/songs", status_code=201)
async def submit_song(payload: dict, user: User = Depends(require_any_user), db: Session = Depends(get_db)):
    from ..schemas import SongSubmitRequest

    req = SongSubmitRequest(**payload)
    event = _active_event(db)
    if event is None:
        raise HTTPException(403, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    config = db.get(EventConfig, event.id)
    try:
        track_id = resolve_track_id(req.spotify_track_id or req.link or "")
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    # PLG-ANF-012: plugin `event` hook on_song_added; a veto rejects the submission (409)
    from ..plugins.registry import emit_event

    veto = emit_event("on_song_added", {
        "track_id": track_id,
        "user_id": user.id,
        "event_id": event.id,
        "overrides": sorted(req.overrides or []),
        "comment": req.override_comment or "",
    })
    if veto:
        raise HTTPException(409, {"error": {"code": "vetoed_by_plugin", "message": veto}})
    from ..services.playback import get_valid_token

    admin_token = await get_valid_token(db, "admin") or ""
    try:
        song = await add_song(
            db, _spotify_client(), event, config, track_id, admin_token,
            user=user, overrides=set(req.overrides or []), override_comment=req.override_comment,
        )
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return {"id": song.id, "title": song.title, "position": song.position_in_playlist}


@router.delete("/songs/{song_id}")
async def remove_my_song(song_id: int, user: User = Depends(require_any_user), db: Session = Depends(get_db)):
    event = _active_event(db)
    song = db.get(Song, song_id) if event else None
    if song is None or event is None or song.event_id != event.id:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Song nicht gefunden"}})
    from ..services.playback import get_valid_token

    try:
        await remove_song_async(db, _spotify_client(), event, song, await get_valid_token(db, "admin") or "", actor=user, via_user=True)
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return {"ok": True}
