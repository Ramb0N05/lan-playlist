"""Playlist direct edit routes (ANF-038..045, ANF-075). Admin + playlist_manager."""

from __future__ import annotations

import time
from collections import deque

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import require_permission
from ..config import get_settings
from ..db import get_db
from ..models import Event, Song, TrackCache, User, display_name_of
from ..schemas import AdminSongAddRequest, AssignRequest, AutoShuffleRequest, ReAddRequest, ReorderRequest, ShuffleRequest
from ..services.playback import get_valid_token
from ..services.playlist import PlaylistError, add_song, assign_song, remove_song_async, reorder_song, resolve_track_id, shuffle_playlist, unassign_song
from ..spotify.client import SpotifyClient, SpotifyError

router = APIRouter(prefix="/api/admin/playlist", tags=["admin-playlist"])

# block 4: sliding-window rate limit for the manual sync, 10 calls per hour per user
SYNC_RATE_WINDOW_SEC = 3600.0
SYNC_RATE_LIMIT = 10
_sync_windows: dict[int, deque[float]] = {}


def _reset_sync_rate_state() -> None:
    _sync_windows.clear()


def _check_sync_rate_limit(user_id: int, now: float) -> None:
    """Raise HTTP 429 when the user already made SYNC_RATE_LIMIT syncs within the window."""
    window = _sync_windows.setdefault(user_id, deque())
    cutoff = now - SYNC_RATE_WINDOW_SEC
    while window and window[0] <= cutoff:
        window.popleft()
    if len(window) >= SYNC_RATE_LIMIT:
        wait = max(1, int(window[0] + SYNC_RATE_WINDOW_SEC - now) + 1)
        raise HTTPException(429, {"error": {"code": "sync_rate_limited", "message": f"Zu viele Synchronisierungen - bitte in {wait} Sekunden erneut versuchen", "details": {"retry_after_sec": wait}}})
    window.append(now)


def _active_event(db: Session) -> Event | None:
    return db.execute(select(Event).where(Event.status == "active")).scalars().first()


@router.get("")
async def get_playlist(db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.view"))):
    """D-101: DB state only, instantly - no Spotify call on page view/poll.
    Playlist meta (name/public/total_tracks) comes from the AppSetting cache
    written by the last sync; null values when never synced."""
    event = _active_event(db)
    if event is None:
        return {"songs": [], "playlist_id": None, "auto_shuffle": False, "waveform_source": get_settings().waveform_source}  # D-487
    from ..models import EventConfig

    config = db.get(EventConfig, event.id)
    from ..services.playlist import _get_playlist_meta

    songs = db.execute(select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist, Song.id)).scalars().all()
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    user_roles = {u.id: u.role for u in db.execute(select(User)).scalars().all()}
    from ..models import Role

    # B3: display names per internal role name for the role badges
    role_display_names = {r.name: r.display_name for r in db.execute(select(Role)).scalars().all()}

    try:
        default_role = db.execute(select(Role).where(Role.is_default == 1)).scalar_one_or_none()
        default_role_name = default_role.name if default_role else "user"
    except Exception:
        default_role_name = "user"
    playlist_info = _get_playlist_meta(db, event.id) or {"name": None, "public": None, "total_tracks": None}
    # B4: lazy backfill of cover_url_300 for cache rows still NULL before reading the covers
    from ..services.playback import backfill_cover_300, backfill_cover_urls

    await backfill_cover_300(db, [s.spotify_track_id for s in songs])
    await backfill_cover_urls(db, [s.spotify_track_id for s in songs])  # D-513: all album images for the large cover
    # MOD-383: covers from the TrackCache + DB-only display fallback (same as public queue)
    from ..services.playlist import large_cover_url, song_display_fields

    caches = {c.spotify_track_id: c for c in db.execute(select(TrackCache)).scalars().all()}
    # D-536: complete flag (coverage == 1.0) per song recording - daemon mode only
    waveform_complete: dict[str, bool] = {}
    if get_settings().waveform_source == "daemon":
        from ..services import waveform_recording

        waveform_complete = waveform_recording.recordings_complete(db, event.id, [s.spotify_track_id for s in songs])
    song_rows = []
    for s in songs:
        title, artist, duration_ms = song_display_fields(s, caches.get(s.spotify_track_id))
        cache = caches.get(s.spotify_track_id)
        song_rows.append({
            "id": s.id, "title": title, "artist": artist, "duration_ms": duration_ms,
            "position": s.position_in_playlist, "added_at": s.added_at,
            "added_by": users.get(s.added_by_user_id) if s.added_by_user_id else None,
            "added_by_role": user_roles.get(s.added_by_user_id) if s.added_by_user_id else None,
            "added_by_role_display_name": role_display_names.get(user_roles[s.added_by_user_id]) if s.added_by_user_id and s.added_by_user_id in user_roles else None,  # B3
            "default_role": default_role_name,
            "privileged": s.added_by_user_id is None,
            "spotify_track_id": s.spotify_track_id,  # D-458: Spotify link in the detail dialog
            "cover_url": cache.cover_url if cache else None,
            "cover_url_300": cache.cover_url_300 if cache else None,  # B4: ~300px variant, frontend falls back to cover_url
            "cover_url_large": large_cover_url(cache),  # D-513: large source (smallest > 300 px)
            "waveform_complete": waveform_complete.get(s.spotify_track_id) if waveform_complete else None,  # D-536: null outside daemon mode
            "removed": s.removed_at is not None,  # B4: played songs removed from Spotify stay listed as ENTFERNT
            "removed_at": s.removed_at,
            "added_by_user_id": s.added_by_user_id,  # B4: preselects the old user in the re-add dialog
        })
    return {
        "playlist_id": event.active_playlist_id,
        "playlist": playlist_info,
        "songs": song_rows,
        "auto_shuffle": bool(config.auto_shuffle) if config else False,  # MOD-399 (D-089)
        "waveform_source": get_settings().waveform_source,  # D-487: frontend shows the re-record button only in daemon mode
    }


@router.post("/sync")
async def sync_playlist_now(db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.sync"))):
    """D-101 + block 4: manual full reconcile immediately (no waiting for a tick), own
    permission playlist.sync, rate-limited to 10 calls/hour/user (sliding window);
    stores the new snapshot + playlist meta; audit stays the playlist_sync pattern."""
    _check_sync_rate_limit(actor.id, time.time())
    event = _active_event(db)
    if event is None:
        raise HTTPException(403, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    token = await get_valid_token(db, "admin")
    if not token:
        raise HTTPException(503, {"error": {"code": "no_token", "message": "Kein Admin-Token vorhanden"}})
    from ..services.playlist import sync_event_playlist

    try:
        result = await sync_event_playlist(db, SpotifyClient(), event, token)
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return result


@router.post("/shuffle")
async def shuffle(payload: ShuffleRequest | None = None, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.shuffle"))):
    """MOD-399 (D-089) + D-551..D-557: shuffle the active event's playlist - DB order
    first (mode from the optional body, default "random"), then the Spotify transfer with
    ceil(N/100) calls. An invalid mode is a 422 via the schema validator."""
    event = _active_event(db)
    if event is None:
        raise HTTPException(403, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    token = await get_valid_token(db, "admin")
    if not token:
        raise HTTPException(503, {"error": {"code": "no_token", "message": "Kein Admin-Token vorhanden"}})
    mode = payload.mode if payload is not None else "random"
    try:
        result = await shuffle_playlist(db, SpotifyClient(), event, token, actor, mode=mode)
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return result


@router.put("/auto-shuffle")
async def set_auto_shuffle(payload: AutoShuffleRequest, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.shuffle"))):
    """MOD-399 (D-089): persist the auto-shuffle flag on the active event's config."""
    from ..services import audit
    from ..models import EventConfig

    event = _active_event(db)
    if event is None:
        raise HTTPException(403, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    config = db.get(EventConfig, event.id)
    if config is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Event-Konfiguration nicht gefunden"}})
    old = bool(config.auto_shuffle)
    config.auto_shuffle = 1 if payload.enabled else 0
    audit.log_action(
        db, "config_change",
        {"event_id": event.id, "key": "auto_shuffle", "old_value": old, "new_value": payload.enabled},
        actor_user_id=actor.id,
    )
    db.commit()
    return {"ok": True, "auto_shuffle": payload.enabled}


@router.post("/songs", status_code=201)
async def admin_add_song(payload: AdminSongAddRequest, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.edit"))):
    event = _active_event(db)
    if event is None:
        raise HTTPException(403, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    from ..models import EventConfig

    config = db.get(EventConfig, event.id)
    try:
        track_id = resolve_track_id(payload.spotify_track_id or payload.link or "")
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    target_user = None
    if not payload.privileged and payload.added_by_user_id is not None:
        target_user = db.get(User, payload.added_by_user_id)
    try:
        song = await add_song(
            db, SpotifyClient(), event, config, track_id, await get_valid_token(db, "admin") or "",
            user=target_user, overrides=set(payload.overrides or []), override_comment=payload.override_comment,
        )
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return {"id": song.id, "title": song.title, "position": song.position_in_playlist}


@router.delete("/songs/{song_id}")
async def admin_remove_song(song_id: int, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.edit"))):
    event = _active_event(db)
    song = db.get(Song, song_id)
    if event is None or song is None or song.event_id != event.id:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Song nicht gefunden"}})
    try:
        await remove_song_async(db, SpotifyClient(), event, song, await get_valid_token(db, "admin") or "", actor=actor)
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return {"ok": True}


@router.delete("/songs/{song_id}/hard")
async def admin_hard_delete_song(song_id: int, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.edit"))):
    """S1: permanently delete a removed (ENTFERNT) song - its play_history (with the
    play_confirmed_seconds rows via ON DELETE CASCADE) and its daemon waveform
    recording are deleted with it. Active songs (removed_at NULL) are rejected."""
    from ..services import audit
    from ..services.playlist import hard_delete_song

    event = _active_event(db)
    song = db.get(Song, song_id)
    if event is None or song is None or song.event_id != event.id:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Song nicht gefunden"}})
    if song.removed_at is None:
        raise HTTPException(409, {"error": {"code": "not_removed", "message": "Song ist nicht als entfernt markiert"}})
    hard_delete_song(db, event.id, song)
    audit.log_action(
        db, "song_hard_delete",
        {"event_id": event.id, "song_id": song.id, "spotify_track_id": song.spotify_track_id,
         "title": song.title, "artist": song.artist},
        actor_user_id=actor.id,
    )
    db.commit()
    return {"ok": True}


@router.post("/songs/{song_id}/re-add", status_code=201)
async def readd_song_route(song_id: int, payload: ReAddRequest, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.edit"))):
    """B4: re-add a removed song - body {user_id | null (privileged), override_comment?}.
    Full validation chain + budget charge like a normal add (the old user is the
    caller's preselected default), then removed_at is cleared and the song moves to
    the end of the queue."""
    from ..services.playlist import readd_song
    from ..models import EventConfig

    event = _active_event(db)
    song = db.get(Song, song_id)
    if event is None or song is None or song.event_id != event.id:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Song nicht gefunden"}})
    if song.removed_at is None:
        raise HTTPException(409, {"error": {"code": "not_removed", "message": "Song ist nicht als entfernt markiert"}})
    target_user = None
    if payload.user_id is not None:
        target_user = db.get(User, payload.user_id)
        if target_user is None:
            raise HTTPException(404, {"error": {"code": "user_not_found", "message": "Nutzer nicht gefunden"}})
    config = db.get(EventConfig, event.id)
    try:
        song = await readd_song(
            db, SpotifyClient(), event, config, song, await get_valid_token(db, "admin") or "",
            user=target_user, override_comment=payload.override_comment,
        )
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return {"id": song.id, "title": song.title, "position": song.position_in_playlist}


@router.put("/songs/{song_id}/assign")
async def assign(song_id: int, payload: AssignRequest, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.edit"))):
    event = _active_event(db)
    song = db.get(Song, song_id)
    if event is None or song is None or song.event_id != event.id:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Song nicht gefunden"}})
    from ..models import EventConfig

    try:
        await assign_song(db, SpotifyClient(), event, db.get(EventConfig, event.id), song, payload.user_id, await get_valid_token(db, "admin") or "", actor, payload.override_comment)
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return {"ok": True}


@router.put("/songs/{song_id}/unassign")
async def unassign(song_id: int, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.edit"))):
    event = _active_event(db)
    song = db.get(Song, song_id)
    if event is None or song is None or song.event_id != event.id:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Song nicht gefunden"}})
    try:
        await unassign_song(db, event, song, actor)
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return {"ok": True}


@router.get("/recordings/diagnose")
async def diagnose_waveform_recordings(db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.view"))):
    """D-527: read-only waveform-recording diagnostic of the active event (for verifying the
    production data without any write): per track status, recording_plays, stored vs
    expected 100 ms blocks and the missing block intervals. No Spotify call, no mutation."""
    from ..services import waveform_recording

    event = _active_event(db)
    if event is None:
        raise HTTPException(403, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    return {"event_id": event.id, "recordings": waveform_recording.diagnose_recordings(db, event.id)}


@router.post("/waveforms/invalidate")
async def invalidate_all_waveforms(db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.edit"))):
    """D-495: invalidate ALL stored daemon waveforms of the active event (re-record on
    the next play of each song). Idempotent; response {"ok": true, "invalidated": n}."""
    from ..services import audit, waveform_recording

    event = _active_event(db)
    if event is None:
        raise HTTPException(403, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    n = waveform_recording.invalidate_all(db, event.id)
    audit.log_action(
        db, "waveform_invalidate",
        {"event_id": event.id, "scope": "all", "invalidated": n},
        actor_user_id=actor.id,
    )
    db.commit()
    return {"ok": True, "invalidated": n}


@router.post("/songs/{song_id}/waveform/invalidate")
async def invalidate_song_waveform(song_id: int, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.edit"))):
    """D-487: mark the song's stored daemon waveform (active event) for re-recording -
    status "invalidated". The stored values stay and are still served (the old wave
    remains visible until the song plays again and the live override replaces it);
    the next recording resets the row and starts at block 0. Idempotent: no row or
    already "invalidated" -> {"ok": True} as well."""
    from ..services import audit, waveform_recording
    from ..timeutil import utcnow_iso

    event = _active_event(db)
    song = db.get(Song, song_id)
    if event is None or song is None or song.event_id != event.id:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Song nicht gefunden"}})
    row = waveform_recording.get_recording(db, event.id, song.spotify_track_id)
    if row is not None and row.status != "invalidated":
        row.status = "invalidated"
        row.updated_at = utcnow_iso()
    audit.log_action(
        db, "waveform_invalidate",
        {"event_id": event.id, "song_id": song.id, "spotify_track_id": song.spotify_track_id},
        actor_user_id=actor.id,
    )
    db.commit()
    return {"ok": True}


@router.post("/play-stats/clear")
async def clear_play_stats(db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.edit"))):
    """D-601: reset ALL play counter rows of the active event to plays = 0 and
    partial_plays = 0 (full plays and partial plays in one step). Permission like the
    waveform-invalidate endpoints (playlist.edit); no active event -> 404.
    Response {"cleared": n}; audit action play_stats_clear with event_id and row count."""
    from ..services import audit, play_counters
    from ..services.playlist import delete_removed_songs

    event = _active_event(db)
    if event is None:
        raise HTTPException(404, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    removed_songs = delete_removed_songs(db, event.id)  # B4: ENTFERNT rows endgültig löschen
    n = play_counters.clear_play_counters(db, event.id)
    audit.log_action(
        db, "play_stats_clear",
        {"event_id": event.id, "cleared": n, "removed_songs_deleted": removed_songs},
        actor_user_id=actor.id,
    )
    db.commit()
    return {"cleared": n, "removed_songs_deleted": removed_songs}


@router.put("/reorder")
async def reorder(payload: ReorderRequest, db: Session = Depends(get_db), actor: User = Depends(require_permission("playlist.reorder"))):
    event = _active_event(db)
    song = db.get(Song, payload.song_id)
    if event is None or song is None or song.event_id != event.id:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Song nicht gefunden"}})
    try:
        await reorder_song(db, SpotifyClient(), event, song, payload.new_position, await get_valid_token(db, "admin") or "", actor)
    except PlaylistError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message, "details": exc.details}})
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return {"ok": True}
