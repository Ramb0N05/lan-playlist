"""Playlist operations via the Spotify Web API with the admin account (ANF-030..045, ANF-155, ANF-156).

All writes go through the Spotify client (never direct from routes), every
change is audit-logged with the returned snapshot_id (ANF-045), and track
metadata is cached in track_cache so repeat submissions cause no API call
(ANF-032).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..models import Event, EventConfig, PlayHistory, Song, TrackCache, TrackWaveformRecording, User, UserEventState, display_name_of
from ..spotify.links import LinkParseError, parse_track_link
from ..timeutil import utcnow_iso
from . import audit, budget
from .validation_chain import ChainContext, ChainViolation, duplicate_in_playlist, run_chain


class PlaylistError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


def pick_cover_300(images: list) -> str | None:
    """Block 6: pick the image closest to 300x300 px (Spotify sends several sizes)."""
    best_url = None
    best_dist = None
    for img in images or []:
        url = img.get("url")
        width = img.get("width") or 0
        if not url:
            continue
        dist = abs(width - 300)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_url = url
    return best_url


def serialize_cover_urls(images: list) -> str | None:
    """D-513: store ALL available album images as a JSON list [{url, width, height}]
    on TrackCache.cover_urls (the source for the large-cover selection)."""
    entries = []
    for img in images or []:
        url = img.get("url")
        if not url:
            continue
        entries.append({"url": url, "width": img.get("width") or 0, "height": img.get("height") or 0})
    if not entries:
        return None
    return json.dumps(entries, ensure_ascii=False)


def parse_cover_urls(raw: str | None) -> list:
    """D-513: parse TrackCache.cover_urls back into a list (never raises)."""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    return data if isinstance(data, list) else []


def pick_cover_large(images: list) -> str | None:
    """D-513: large-cover selection - the SMALLEST source with width > 300 (usually
    640x640), fallback the largest available source."""
    usable = [img for img in images or [] if img.get("url")]
    if not usable:
        return None
    over = [img for img in usable if (img.get("width") or 0) > 300]
    if over:
        return min(over, key=lambda img: img.get("width") or 0)["url"]
    return max(usable, key=lambda img: img.get("width") or 0)["url"]


def large_cover_url(cache) -> str | None:
    """D-513: large cover of a TrackCache row - selection over the stored cover_urls list."""
    if cache is None:
        return None
    return pick_cover_large(parse_cover_urls(cache.cover_urls))


async def get_track_metadata(db: Session, spotify_client, track_id: str, admin_token: str) -> TrackCache:
    """Return cached track metadata or fetch it once via GET /v1/tracks/{id} (ANF-032)."""
    cached = db.get(TrackCache, track_id)
    if cached is not None:
        return cached
    data = await spotify_client.get_track(track_id, admin_token)
    artists = ", ".join(a["name"] for a in data.get("artists", []))
    images = data.get("album", {}).get("images", [])
    cover = images[-1]["url"] if images else None
    entry = TrackCache(
        spotify_track_id=track_id,
        title=data["name"],
        artist=artists,
        duration_ms=data["duration_ms"],
        cover_url=cover,
        cover_url_300=pick_cover_300(images),
        cover_urls=serialize_cover_urls(images),  # D-513: all album images for the large-cover selection
        fetched_at=utcnow_iso(),
    )
    db.add(entry)
    db.flush()
    return entry


def resolve_track_id(link_or_id: str) -> str:
    """Accept a raw track ID, a track URL or a spotify: URI (ANF-030)."""
    text = link_or_id.strip()
    if text.startswith("spotify:") or "open.spotify.com" in text:
        try:
            return parse_track_link(text)
        except LinkParseError as exc:
            raise PlaylistError(422, "bad_link", str(exc))
    if text.isalnum() and len(text) == 22:
        return text
    raise PlaylistError(422, "bad_link", "Weder Track-ID noch gültiger Spotify-Track-Link (ANF-030)")


async def add_song(
    db: Session,
    spotify_client,
    event: Event,
    config: EventConfig,
    track_id: str,
    admin_token: str,
    *,
    user: User | None,
    overrides: set[str] | None = None,
    override_comment: str | None = None,
) -> Song:
    """User/admin submission through the validation chain (ANF-036).

    D-567: the synchronous DB sections run via run_in_threadpool, never inline on the
    event loop - adding a song must not block the main process (the UI stays fully
    usable); the Spotify calls stay on the loop as before."""
    from fastapi.concurrency import run_in_threadpool

    track = await get_track_metadata(db, spotify_client, track_id, admin_token)

    def _validate() -> tuple:
        state = None
        if user is not None:
            day_index = _current_day_index(db, event)
            state = budget.ensure_state(db, event, config, user.id, day_index)
        ctx = ChainContext(
            event=event, config=config, state=state,
            track_duration_ms=track.duration_ms,
            duplicate=duplicate_in_playlist(db, event.id, track_id),
            privileged=user is None,
        )
        try:
            fired = run_chain(db, ctx, overrides=overrides if user is None or overrides else overrides)
        except ChainViolation as exc:
            db.rollback()
            raise PlaylistError(exc.status, exc.code, exc.message, exc.details)
        if fired and not override_comment:
            db.rollback()
            raise PlaylistError(422, "comment_required", "Bei Grenzwert-Übergehung ist ein Kommentar Pflicht (ANF-034)")
        return state, fired

    state, fired = await run_in_threadpool(_validate)

    response = await spotify_client.add_items(event.active_playlist_id, [f"spotify:track:{track_id}"], admin_token)
    snapshot = (response or {}).get("snapshot_id")

    def _persist() -> Song:
        if snapshot:
            _store_snapshot(db, event.id, snapshot)
        # D-559: the position follows the configured add_mode (decision tree); after the
        # Spotify append the DB positions are adjusted (renumber pattern) and the sync-pending
        # marker is set so the watchdog transfers the order - no extra Spotify calls per position
        position = _compute_add_position(db, event, config, track_id)
        _set_sync_pending(db, event.id)  # D-101/D-559: next tick reconciles the new order once
        song = Song(
            event_id=event.id,
            spotify_track_id=track_id,
            title=track.title,
            artist=track.artist,
            duration_ms=track.duration_ms,
            added_by_user_id=user.id if user else None,
            added_at=utcnow_iso(),
            position_in_playlist=position,
        )
        db.add(song)
        db.flush()
        # D-559: an insert position <= song count shifts the existing songs right (no collision
        # before renumber_positions, which sorts by position then id)
        count = db.execute(select(func.count(Song.id)).where(Song.event_id == event.id)).scalar_one()
        if position <= count - 1:
            for s in db.execute(select(Song).where(Song.event_id == event.id, Song.id != song.id)).scalars().all():
                if s.position_in_playlist >= position:
                    s.position_in_playlist += 1
        if user is not None and state is not None:
            state.budget_remaining_sec -= track.duration_ms // 1000
        action = "song_add_override" if fired else "song_add"
        audit.log_action(
            db, action,
            {  # MOD-140: concrete details at write time (revert keys song_id/event_id/user_id unchanged)
                "event_id": event.id, "song_id": None, "spotify_track_id": track_id,
                "user_id": user.id if user else None,
                "added_by_user_id": user.id if user else None,
                "added_by": display_name_of(user) if user else None,
                "title": track.title, "artist": track.artist,
                "overridden_steps": fired,
            },
            actor_user_id=user.id if user else None,
            spotify_snapshot_id=snapshot,
            comment=override_comment,
        )
        song_id_holder = song
        db.flush()
        # patch payload with real song id
        entry = db.execute(select(__import__("app.models", fromlist=["AuditLog"]).AuditLog).order_by(__import__("app.models", fromlist=["AuditLog"]).AuditLog.id.desc())).scalars().first()
        payload = json.loads(entry.payload_json)
        payload["song_id"] = song_id_holder.id
        entry.payload_json = json.dumps(payload, ensure_ascii=False)
        renumber_positions(db, event.id)
        db.commit()
        return song

    return await run_in_threadpool(_persist)


def _playlist_entry_track(entry: dict) -> dict | None:
    """MOD-377: tolerant extraction of the track payload from one playlist item entry.

    The current Web API schema carries the payload under "item" (oneOf track/episode,
    nullable); the legacy schema used "track" (deprecated, still sent during the
    deprecation window). Returns None for null payloads, for episodes
    (type != "track") and for entries without a usable id and without a
    spotify:track:{id} uri (e.g. local files, is_local with null id).
    """
    payload = entry.get("item")
    if payload is None:
        payload = entry.get("track")
    if not isinstance(payload, dict):
        return None  # null item (removed/unavailable) or missing/deprecated key
    if payload.get("type") not in (None, "track"):
        return None  # episode or any other non-track item (missing type counts as track)
    if not payload.get("id") and not str(payload.get("uri") or "").startswith("spotify:track:"):
        return None  # local file: no catalog id, uri is spotify:local:...
    return payload


def _next_position(db: Session, event: Event) -> int:
    """WP-2: positions are stored 1-based in the app (ANF-043): the appended song
    is last, so the next position is the number of existing song rows + 1 - no
    Spotify API call needed."""
    count = db.execute(select(func.count(Song.id)).where(Song.event_id == event.id)).scalar_one()
    return count + 1


# --- D-558/D-559: configurable song-add position (EventConfig.add_mode) ---


def _song_is_unplayed(db: Session, song: Song) -> bool:
    """D-559: a song counts as unplayed when it has no PlayHistory row and the persistent
    counter has neither full nor partial plays (existing helpers song_played +
    SongPlayCounter)."""
    from ..models import SongPlayCounter

    if song_played(db, song):
        return False
    counter = db.get(SongPlayCounter, (song.event_id, song.spotify_track_id))
    if counter is not None and ((counter.plays or 0) > 0 or (counter.partial_plays or 0) > 0):
        return False
    return True


def _track_metric(db: Session, event_id: int, track_id: str, field: str):
    """D-559: metric of a track - recording row first (daemon mode), TrackCache mirror
    as fallback (D-549)."""
    from .waveform_recording import get_recording

    row = get_recording(db, event_id, track_id)
    value = getattr(row, field) if row is not None else None
    if value is None:
        cache = db.get(TrackCache, track_id)
        if cache is not None:
            value = getattr(cache, field)
    return value


def _compute_add_position(db: Session, event: Event, config: EventConfig | None, track_id: str) -> int:
    """D-559: the 1-based insert position for a new song per the add_mode decision tree
    (first matching rule wins). append = existing song count + 1 (position at the end).

    1. standard (or any unknown value): end, as before (_next_position)
    2. bleifuss: directly after the currently playing song; when nothing plays and
       nothing is paused: position 1
    3. bossfight: when the new song has an intro_peak_db AND it is the highest among all
       unplayed songs, it moves to the front of the unplayed block; otherwise end
       (a brand-new song without a recording has no intro peak yet -> end)
    4. vorbeben/nachbeben: directly before/after the song with the highest energy_score
       of the whole playlist (played, current and unplayed included); ties -> first
       position; no energy data in the playlist -> end
    5. good_night/wake_up: directly before/after the song with the lowest energy_score,
       same tie/fallback rules
    6. unknown value: end (rule 1/6)
    """
    songs = db.execute(
        select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist, Song.id)
    ).scalars().all()
    append = len(songs) + 1
    mode = (getattr(config, "add_mode", None) or "standard") if config is not None else "standard"
    if mode == "bleifuss":
        from .playback import build_current_playback_state

        state = build_current_playback_state(db)
        if state.get("title") and (state.get("is_playing") or state.get("paused")) and state.get("position"):
            return min(int(state["position"]) + 1, append)
        return 1
    if mode == "bossfight":
        intro = _track_metric(db, event.id, track_id, "intro_peak_db")
        if intro is None:
            return append  # no recording yet -> no intro peak -> end for now
        unplayed = [s for s in songs if _song_is_unplayed(db, s)]
        if not unplayed:
            return append
        peaks = [_track_metric(db, event.id, s.spotify_track_id, "intro_peak_db") for s in unplayed]
        peaks = [p for p in peaks if p is not None]
        if peaks and intro < max(peaks):
            return append  # not the highest intro peak among the unplayed songs
        return min(s.position_in_playlist for s in unplayed)  # front of the unplayed block
    if mode in ("vorbeben", "nachbeben", "good_night", "wake_up"):
        energies = [(s, _track_metric(db, event.id, s.spotify_track_id, "energy_score")) for s in songs]
        energies = [(s, e) for s, e in energies if e is not None]
        if not energies:
            return append  # no energy data in the playlist -> end
        if mode in ("vorbeben", "nachbeben"):
            best_val = max(e for _, e in energies)
        else:
            best_val = min(e for _, e in energies)
        # tie -> first position in playlist order
        target = min((s for s, e in energies if e == best_val), key=lambda s: s.position_in_playlist)
        offset = 1 if mode in ("nachbeben", "wake_up") else 0
        return min(target.position_in_playlist + offset, append)
    return append  # standard + unknown values


def _current_day_index(db: Session, event: Event) -> int:
    from ..models import AppSetting

    row = db.get(AppSetting, f"sunrise_applied_{event.id}")
    applied = int(row.value) if row and row.value else 0
    return applied if applied >= 1 else 1


def song_played(db: Session, song: Song) -> bool:
    return db.execute(select(PlayHistory.id).where(PlayHistory.song_id == song.id)).first() is not None


def _current_playing_track_id(db: Session) -> str | None:
    """B4: the track id of the currently playing song, read straight from the stored
    sources (watchdog snapshot current_track, else the daemon report matched by
    title/artist). Read-only on purpose: it is also called inside the reconcile's
    write transaction, where build_current_playback_state's cache-fallback commits
    must not run."""
    from ..models import AppSetting, PlaybackDevice

    watchdog_raw = db.get(AppSetting, "watchdog_last")
    if watchdog_raw and watchdog_raw.value:
        try:
            track = json.loads(watchdog_raw.value).get("current_track")
        except Exception:
            track = None
        if track:
            return track
    device = db.execute(select(PlaybackDevice)).scalars().first()
    if device is not None and device.last_report_json:
        try:
            playback = (json.loads(device.last_report_json) or {}).get("playback") or {}
        except Exception:
            playback = {}
        tid = playback.get("track_id") or playback.get("spotify_track_id")
        if tid:
            return tid
        title = playback.get("title")
        if title:
            from .playback.matching import _artist_matches, _norm_text

            event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
            if event is not None:
                for s in db.execute(select(Song).where(Song.event_id == event.id)).scalars().all():
                    if _norm_text(s.title) == _norm_text(title) and _artist_matches(s.artist, playback.get("artist")):
                        return s.spotify_track_id
    return None


def should_hard_delete(db: Session, event: Event, song: Song) -> bool:
    """S1: a removed song is hard-deleted only when it has NO PlayHistory row AND no
    partial plays (counter missing or partial_plays == 0) AND is not the currently
    playing track (currently playing counts as a partial play). Every other removed
    song only gets removed_at (ENTFERNT) and keeps its play_history/play_confirmed_seconds."""
    if song_played(db, song):
        return False
    from ..models import SongPlayCounter

    counter = db.get(SongPlayCounter, (event.id, song.spotify_track_id))
    if counter is not None and counter.partial_plays > 0:
        return False
    return _current_playing_track_id(db) != song.spotify_track_id


def song_display_fields(song: Song, cache: TrackCache | None) -> tuple[str, str, int]:
    """MOD-383: DB-only display fallback for a queue row (never calls Spotify):
    Song values when the stored title is usable, else TrackCache values (duration
    only when the Song row has 0), else the raw spotify track id as last-resort title."""
    if song.title and song.title != song.spotify_track_id:
        return song.title, song.artist, song.duration_ms
    if cache is not None and cache.title:
        duration_ms = song.duration_ms if song.duration_ms != 0 else cache.duration_ms
        return cache.title, cache.artist, duration_ms
    return song.spotify_track_id, song.artist, song.duration_ms


async def remove_song_async(db: Session, spotify_client, event: Event, song: Song, admin_token: str, *, actor: User | None, override_comment: str | None = None, via_user: bool = False) -> None:
    if via_user:
        if song.added_by_user_id != (actor.id if actor else None):
            raise PlaylistError(403, "not_own_song", "Nur eigene Songs können entfernt werden (ANF-041)")
        if song_played(db, song):
            raise PlaylistError(403, "already_played", "Song wurde bereits abgespielt und kann nicht entfernt werden (ANF-041)")
    playlist = await spotify_client.get_playlist(event.active_playlist_id, admin_token)
    snapshot = playlist.get("snapshot_id")
    response = await spotify_client.remove_items(event.active_playlist_id, [f"spotify:track:{song.spotify_track_id}"], snapshot, admin_token)
    new_snapshot = (response or {}).get("snapshot_id")
    if new_snapshot:
        _store_snapshot(db, event.id, new_snapshot)
        _set_sync_pending(db, event.id)  # D-101
    if song.added_by_user_id is not None:
        from ..models import AppSetting

        day_index = _current_day_index(db, event)
        state = budget.get_state(db, event.id, song.added_by_user_id, day_index)
        if state is not None:
            state.budget_remaining_sec += song.duration_ms // 1000
    if should_hard_delete(db, event, song):
        # S1: no play history, no partial plays, not currently playing -> hard delete
        # (ON DELETE CASCADE cleans play_history/play_confirmed_seconds)
        db.delete(song)
    else:
        # played songs stay as removed (ENTFERNT) with their play history intact
        song.removed_at = utcnow_iso()
    renumber_positions(db, event.id)
    # T4: a removal with an override comment is logged as song_remove_override
    audit.log_action(
        db, "song_remove_override" if override_comment else "song_remove",
        {"event_id": event.id, "song_id": song.id, "spotify_track_id": song.spotify_track_id,
         "title": song.title, "artist": song.artist},  # C6: human-readable audit rendering
        actor_user_id=actor.id if actor else None,
        spotify_snapshot_id=(response or {}).get("snapshot_id"),
        comment=override_comment,
    )
    db.commit()


async def readd_song(db: Session, spotify_client, event: Event, config: EventConfig, song: Song, admin_token: str, *, user: User | None, override_comment: str | None = None) -> Song:
    """B4: re-add a removed song (removed_at set) - full validation chain + budget
    charge like a normal add (ANF-036), then removed_at is cleared and the song
    moves to the end of the active queue. The old added_by_user is the default
    choice of the caller (admin dialog); privileged re-add is possible."""
    from fastapi.concurrency import run_in_threadpool

    track_id = song.spotify_track_id

    def _validate() -> tuple:
        state = None
        if user is not None:
            day_index = _current_day_index(db, event)
            state = budget.ensure_state(db, event, config, user.id, day_index)
        ctx = ChainContext(
            event=event, config=config, state=state,
            track_duration_ms=song.duration_ms,
            # B4: the removed row itself does not count as duplicate (removed_at set);
            # another ACTIVE row with the same track still does
            duplicate=duplicate_in_playlist(db, event.id, track_id),
            privileged=user is None,
        )
        try:
            fired = run_chain(db, ctx, overrides=set())
        except ChainViolation as exc:
            db.rollback()
            raise PlaylistError(exc.status, exc.code, exc.message, exc.details)
        if fired and not override_comment:
            db.rollback()
            raise PlaylistError(422, "comment_required", "Bei Grenzwert-Übergehung ist ein Kommentar Pflicht (ANF-034)")
        return state, fired

    state, fired = await run_in_threadpool(_validate)

    response = await spotify_client.add_items(event.active_playlist_id, [f"spotify:track:{track_id}"], admin_token)
    snapshot = (response or {}).get("snapshot_id")

    def _persist() -> Song:
        if snapshot:
            _store_snapshot(db, event.id, snapshot)
        _set_sync_pending(db, event.id)  # D-101
        song.removed_at = None
        song.added_by_user_id = user.id if user else None
        song.added_at = utcnow_iso()
        active_count = db.execute(
            select(func.count(Song.id)).where(Song.event_id == event.id, Song.removed_at.is_(None))
        ).scalar_one()
        song.position_in_playlist = active_count + 1
        if user is not None and state is not None:
            state.budget_remaining_sec -= song.duration_ms // 1000
        action = "song_add_override" if fired else "song_add"
        audit.log_action(
            db, action,
            {
                "event_id": event.id, "song_id": song.id, "spotify_track_id": track_id,
                "user_id": user.id if user else None,
                "added_by_user_id": user.id if user else None,
                "added_by": display_name_of(user) if user else None,
                "title": song.title, "artist": song.artist,
                "readded": True,
                "overridden_steps": fired,
            },
            actor_user_id=user.id if user else None,
            spotify_snapshot_id=snapshot,
            comment=override_comment,
        )
        renumber_positions(db, event.id)
        db.commit()
        return song

    return await run_in_threadpool(_persist)


def hard_delete_song(db: Session, event_id: int, song: Song) -> None:
    """S1: permanently delete one song row together with its play_history (the
    dependent play_confirmed_seconds rows go via ON DELETE CASCADE) and its
    daemon waveform recording. Used by the admin hard-delete endpoint and by
    delete_removed_songs."""
    db.execute(delete(PlayHistory).where(PlayHistory.song_id == song.id))
    db.execute(
        delete(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id == song.spotify_track_id,
        )
    )
    db.delete(song)


def delete_removed_songs(db: Session, event_id: int) -> int:
    """B4: permanently delete all removed songs of the event (used by the
    play-stats clear endpoint) including their play_history and daemon waveform
    recording rows. Returns the number of deleted song rows."""
    removed = db.execute(
        select(Song).where(Song.event_id == event_id, Song.removed_at.isnot(None))
    ).scalars().all()
    for song in removed:
        hard_delete_song(db, event_id, song)
    db.flush()
    return len(removed)


async def reorder_song(db: Session, spotify_client, event: Event, song: Song, new_position: int, admin_token: str, actor: User) -> None:
    playlist = await spotify_client.get_playlist(event.active_playlist_id, admin_token)
    snapshot = playlist.get("snapshot_id")
    # app stores 1-based positions; the Spotify API uses 0-based indexes
    old_pos = song.position_in_playlist
    response = await spotify_client.reorder_items(
        event.active_playlist_id,
        range_start=old_pos - 1,
        insert_before=new_position - 1 if new_position < old_pos else new_position,
        token=admin_token,
        snapshot_id=snapshot,
    )
    new_snapshot = (response or {}).get("snapshot_id")
    if new_snapshot:
        _store_snapshot(db, event.id, new_snapshot)
        _set_sync_pending(db, event.id)  # D-101
    song.position_in_playlist = new_position
    renumber_positions(db, event.id)
    audit.log_action(
        db, "reorder",
        {"event_id": event.id, "song_id": song.id, "from": old_pos, "to": new_position},  # C6: real old position
        actor_user_id=actor.id,
        spotify_snapshot_id=(response or {}).get("snapshot_id"),
    )
    db.commit()


async def assign_song(db: Session, spotify_client, event: Event, config: EventConfig, song: Song, user_id: int, admin_token: str, actor: User, override_comment: str | None = None) -> None:
    """Assign a song to a user; budget is charged with warning + override (ANF-039)."""
    day_index = _current_day_index(db, event)
    state = budget.ensure_state(db, event, config, user_id, day_index)
    if song.duration_ms // 1000 > state.budget_remaining_sec and not override_comment:
        raise PlaylistError(422, "budget_exceeded", "Song passt nicht ins Budget des Nutzers; Übergehung nur mit Kommentar (ANF-039)")
    song.added_by_user_id = user_id
    state.budget_remaining_sec -= song.duration_ms // 1000
    assigned_user = db.get(User, user_id)
    audit.log_action(
        db, "song_assign",
        {"event_id": event.id, "song_id": song.id, "user_id": user_id,
         "user": display_name_of(assigned_user) if assigned_user else None,  # C6: human-readable audit rendering
         "day_index": day_index},  # B4: the charged day, so a revert refunds exactly this state
        actor_user_id=actor.id, comment=override_comment,
    )
    db.commit()


async def unassign_song(db: Session, event: Event, song: Song, actor: User) -> None:
    """Unassign a song (back to privileged); budget is refunded (ANF-040)."""
    if song.added_by_user_id is not None:
        from ..models import AppSetting

        day_index = _current_day_index(db, event)
        state = budget.get_state(db, event.id, song.added_by_user_id, day_index)
        if state is not None:
            state.budget_remaining_sec += song.duration_ms // 1000
    prev_user = db.get(User, song.added_by_user_id) if song.added_by_user_id is not None else None
    song.added_by_user_id = None
    audit.log_action(db, "song_unassign", {"event_id": event.id, "song_id": song.id,
                                           "user": display_name_of(prev_user) if prev_user else None}, actor_user_id=actor.id)  # C6: human-readable audit rendering
    db.commit()


def renumber_positions(db: Session, event_id: int) -> None:
    """Positions are always consecutive 1..N matching the playlist order (no duplicates).
    B4: removed songs (removed_at set) keep their old position and are skipped - only
    active songs are renumbered."""
    # flush pending position updates first: the session runs with autoflush=False, so the
    # re-query below would otherwise read the OLD DB positions and renumber in the old
    # order (e.g. after the sync's per-song position assignment in _reconcile_playlist_sync_txn)
    db.flush()
    songs = db.execute(
        select(Song).where(Song.event_id == event_id, Song.removed_at.is_(None)).order_by(Song.position_in_playlist, Song.id)
    ).scalars().all()
    for i, s in enumerate(songs, start=1):
        s.position_in_playlist = i
    db.flush()


def _get_stored_snapshot(db: Session, event_id: int) -> str | None:
    """Last known playlist snapshot_id persisted in AppSetting (WP-1)."""
    from ..models import AppSetting

    row = db.get(AppSetting, f"playlist_snapshot_id_{event_id}")
    return row.value if row else None


def _store_snapshot(db: Session, event_id: int, snapshot_id: str) -> None:
    from ..models import AppSetting

    key = f"playlist_snapshot_id_{event_id}"
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=snapshot_id))
        db.flush()  # make the new row visible to the next db.get even with autoflush=False
    else:
        row.value = snapshot_id


# --- D-101: event-driven sync markers and playlist meta cache ---

def _sync_pending_key(event_id: int) -> str:
    return f"playlist_sync_pending_{event_id}"


def _get_sync_pending(db: Session, event_id: int) -> bool:
    """True when a successful write since the last reconcile asks for a sync (D-101)."""
    from ..models import AppSetting

    row = db.get(AppSetting, _sync_pending_key(event_id))
    return bool(row and row.value == "1")


def _set_sync_pending(db: Session, event_id: int) -> None:
    """Mark the event playlist as dirty: the next watchdog tick runs one full
    reconcile (multiple actions before the tick coalesce into this one sync).
    D-468: the in-memory desync-B expectation is rebuilt from the new positions
    after the pending sync ran (handled in scheduler/jobs.py)."""
    from ..models import AppSetting

    row = db.get(AppSetting, _sync_pending_key(event_id))
    if row is None:
        db.add(AppSetting(key=_sync_pending_key(event_id), value="1"))
        db.flush()
    else:
        row.value = "1"


def _clear_sync_pending(db: Session, event_id: int) -> None:
    from ..models import AppSetting

    row = db.get(AppSetting, _sync_pending_key(event_id))
    if row is not None:
        db.delete(row)


def _initial_sync_key(event_id: int) -> str:
    return f"initial_sync_done_{event_id}"


def _get_initial_sync_done(db: Session, event_id: int) -> bool:
    """True once the initial playlist sync ran for the event (even when the playlist
    stayed empty) - the initial sync must happen exactly once per event."""
    from ..models import AppSetting

    row = db.get(AppSetting, _initial_sync_key(event_id))
    return bool(row and row.value == "1")


def _set_initial_sync_done(db: Session, event_id: int) -> None:
    from ..models import AppSetting

    row = db.get(AppSetting, _initial_sync_key(event_id))
    if row is None:
        db.add(AppSetting(key=_initial_sync_key(event_id), value="1"))
        db.flush()
    else:
        row.value = "1"


def _playlist_meta_key(event_id: int) -> str:
    return f"playlist_meta_{event_id}"


def _store_playlist_meta(db: Session, event_id: int, meta: dict) -> None:
    """Cache playlist name/public/total_tracks (JSON) so the admin playlist view
    needs no Spotify call (D-101); written by every full sync."""
    from ..models import AppSetting

    row = db.get(AppSetting, _playlist_meta_key(event_id))
    value = json.dumps(meta, ensure_ascii=False)
    if row is None:
        db.add(AppSetting(key=_playlist_meta_key(event_id), value=value))
        db.flush()
    else:
        row.value = value


def _get_playlist_meta(db: Session, event_id: int) -> dict | None:
    from ..models import AppSetting

    row = db.get(AppSetting, _playlist_meta_key(event_id))
    if row is None:
        return None
    try:
        meta = json.loads(row.value)
    except ValueError:
        return None
    if not isinstance(meta, dict):
        return None
    return {
        "name": meta.get("name"),
        "public": meta.get("public"),
        "total_tracks": meta.get("total_tracks"),
    }


async def ensure_playlist_synced(db: Session, spotify_client, event: Event, admin_token: str) -> dict:
    """Snapshot-gated playlist sync: exactly one get_playlist call per invocation.

    The paginated items are only loaded when the snapshot is missing from the
    response, differs from the stored snapshot, or the event has no song rows
    yet; an unchanged snapshot with existing songs skips the item fetch entirely.
    """
    if not admin_token:
        return {"synced": False, "reason": "no admin token"}
    from fastapi.concurrency import run_in_threadpool

    playlist = await spotify_client.get_playlist(event.active_playlist_id, admin_token)
    snapshot = playlist.get("snapshot_id")
    # D-567: the synchronous DB reads/writes run in the threadpool, not on the event loop
    stored, song_count, initial_done = await run_in_threadpool(
        lambda: (_get_stored_snapshot(db, event.id),
                 db.execute(select(func.count(Song.id)).where(Song.event_id == event.id)).scalar_one(),
                 _get_initial_sync_done(db, event.id))
    )
    if snapshot is not None and snapshot == stored and song_count > 0:
        return {"synced": True, "skipped": True, "snapshot_id": snapshot, "songs": song_count}
    if song_count == 0 and initial_done:
        # initial sync already ran once for this event (playlist may legitimately stay empty)
        return {"synced": True, "skipped": True, "snapshot_id": snapshot, "songs": 0}
    result = await sync_playlist_from_spotify(db, spotify_client, event, admin_token)

    def _finish() -> None:
        if song_count == 0:
            _set_initial_sync_done(db, event.id)
        if snapshot is not None:
            _store_snapshot(db, event.id, snapshot)
        db.commit()

    await run_in_threadpool(_finish)
    return result


async def sync_playlist_from_spotify(db: Session, spotify_client, event: Event, admin_token: str) -> dict:
    """Reconcile the DB with the actual Spotify playlist.

    External changes are picked up: removed songs are deleted, reorders update
    positions, new songs are added without user assignment (privileged).

    Locking discipline (D-529): phase 1 loads ALL item pages with network awaits
    but performs NO database operation on this session, so no SQLite write lock
    is ever held across an await point; phase 2 (_reconcile_playlist_sync) runs
    the complete reconcile in exactly one short synchronous write transaction.
    """
    if not admin_token:
        return {"synced": False, "reason": "no admin token"}
    # Phase 1 (read-only): read playlist items via GET /v1/playlists/{id}/items,
    # paginated via next/offset (official read-playlists tutorial; the playlist
    # object alone is not reliable) - pure in-memory parsing, no DB writes while
    # awaiting network I/O
    entries: list[tuple[str, dict]] = []  # (track_id, raw track payload)
    first_raw: dict | None = None  # kept for the SAFETY warning diagnostics below
    offset = 0
    raw_total = None
    raw_items = 0
    page_count = 0
    while page_count < 50:  # hard cap against endless next-loops
        page = await spotify_client.get_playlist_items(event.active_playlist_id, admin_token, offset=offset, limit=100)
        page_count += 1
        page_items = page.get("items") or []
        raw_items += len(page_items)
        if page_items and first_raw is None:
            first_raw = page_items[0]
        for item in page_items:
            track = _playlist_entry_track(item)  # MOD-377: reads "item" (current) or "track" (legacy)
            if track is None:
                continue  # null item, episode or local file without usable id
            tid = track.get("id")
            if not tid and track.get("uri"):
                # fallback: parse the id from the uri (spotify:track:{id})
                parts = str(track["uri"]).split(":")
                if len(parts) >= 3 and parts[0] == "spotify" and parts[1] == "track":
                    tid = parts[2].split("?")[0]
            if tid:
                entries.append((tid, track))
        raw_total = page.get("total", raw_total)
        if not page.get("next") or not page_items:
            break
        offset += len(page_items)
    # Phase 2: the complete reconcile in one short write transaction - this helper
    # is fully synchronous (no await), so the write lock is never held across an
    # await point and parallel writers (metrics upsert, other sessions) never
    # hit "database is locked" while the sync is running. D-567: the synchronous
    # reconcile runs in the threadpool, not inline on the event loop.
    from fastapi.concurrency import run_in_threadpool

    return await run_in_threadpool(_reconcile_playlist_sync, db, event, entries, raw_items, raw_total, first_raw)


def _reconcile_playlist_sync(db: Session, event: Event, entries: list[tuple[str, dict]], raw_items: int, raw_total, first_raw: dict | None = None) -> dict:
    """B11: run the reconcile in one bounded BEGIN IMMEDIATE write transaction
    (db.write_txn, D-567) so a sync never occupies pool sessions beyond its short
    write phase."""
    from ..db import write_txn

    return write_txn(db, lambda s: _reconcile_playlist_sync_txn(s, event, entries, raw_items, raw_total, first_raw))


def _reconcile_playlist_sync_txn(db: Session, event: Event, entries: list[tuple[str, dict]], raw_items: int, raw_total, first_raw: dict | None = None) -> dict:
    """D-529 phase 2: the complete DB reconcile of one playlist sync in a single
    short write transaction (synchronous - the caller must not await while it
    runs). TrackCache upserts, Song adds/updates, deletions with PlayHistory cleanup,
    renumber_positions and the playlist_sync audit entry; the commit happens in
    the surrounding write_txn (B11)."""
    spotify_order: list[str] = []
    for tid, track in entries:
        spotify_order.append(tid)
        cached = db.get(TrackCache, tid)
        if cached is None:
            artists = ", ".join(a["name"] for a in track.get("artists", []))
            images = (track.get("album") or {}).get("images") or []
            db.add(TrackCache(
                spotify_track_id=tid,
                title=track.get("name", ""),
                artist=artists,
                duration_ms=track.get("duration_ms", 0),
                cover_url=images[-1]["url"] if images else None,
                cover_url_300=pick_cover_300(images),
                cover_urls=serialize_cover_urls(images),  # D-513: all album images
                fetched_at=utcnow_iso(),
            ))
    # MOD-383: flush so the Song-creation loop below sees the new cache rows
    # (without it db.get(TrackCache, tid) misses the pending objects and the
    # Song would be stored with title=tid, artist="", duration_ms=0)
    db.flush()

    existing = {
        s.spotify_track_id: s
        for s in db.execute(select(Song).where(Song.event_id == event.id)).scalars().all()
    }
    added = removed = 0
    for pos, tid in enumerate(spotify_order, start=1):
        song = existing.get(tid)
        if song is None:
            cache = db.get(TrackCache, tid)
            db.add(Song(
                event_id=event.id,
                spotify_track_id=tid,
                title=cache.title if cache else tid,
                artist=cache.artist if cache else "",
                duration_ms=cache.duration_ms if cache else 0,
                added_by_user_id=None,  # externally added -> no assignment
                added_at=utcnow_iso(),
                position_in_playlist=pos,
            ))
            added += 1
        else:
            song.position_in_playlist = pos
            # B4: the song is back in the Spotify playlist -> clear the removed mark
            if song.removed_at is not None:
                song.removed_at = None
            # MOD-383: repair rows created before the flush fix (title == track id or
            # empty artist) from the TrackCache within the same sync run
            cache = db.get(TrackCache, tid)
            if cache is not None and cache.title and (song.title == tid or not song.artist):
                song.title = cache.title
                song.artist = cache.artist
                if song.duration_ms == 0:
                    song.duration_ms = cache.duration_ms
    # SAFETY: never delete DB songs when the read returned no items at all
    # (empty/failed parse must not wipe the app state)
    if spotify_order:
        for tid, song in existing.items():
            if tid not in spotify_order and song.removed_at is None:
                if should_hard_delete(db, event, song):
                    # S1: hard delete; ON DELETE CASCADE cleans play_history and
                    # play_confirmed_seconds - no explicit PlayHistory delete (that
                    # was the FK-IntegrityError source)
                    db.delete(song)
                else:
                    # played song left the Spotify playlist -> keep as ENTFERNT with
                    # its play_history/play_confirmed_seconds rows (play counters
                    # deliberately survive, D-457)
                    song.removed_at = utcnow_iso()
                removed += 1
    else:
        import logging

        logger = logging.getLogger("lan-playlist")
        logger.warning(
            "playlist sync: spotify returned no items (raw total=%s items=%s) - keeping DB songs", raw_total, raw_items
        )
        if first_raw:
            # MOD-377: diagnostic - name the payload key variant found on the first raw entry
            variant = "item" if "item" in first_raw else ("track" if "track" in first_raw else "none")
            logger.warning(
                "playlist sync: first raw item keys=%s payload_key=%s payload=%s",
                list(first_raw.keys()), variant, first_raw.get(variant),
            )
    renumber_positions(db, event.id)
    audit.log_action(
        db, "config_change",
        {"playlist_sync": {"event_id": event.id, "added_unassigned": added, "removed": removed, "total": len(spotify_order), "raw_total": raw_total, "raw_items": raw_items}},
        actor_user_id=None,
    )
    return {"synced": True, "added": added, "removed": removed, "total": len(spotify_order)}


async def sync_event_playlist(db: Session, spotify_client, event: Event, admin_token: str) -> dict:
    """D-101: full reconcile triggered by an event (pending flag, initial fill,
    desync detection, manual endpoint). One GET /v1/playlists/{id} for the
    snapshot + meta, then the paginated item reconcile; stores the new snapshot
    and the playlist meta cache. Audit stays the playlist_sync pattern of
    sync_playlist_from_spotify."""
    if not admin_token:
        return {"synced": False, "reason": "no admin token"}
    playlist = await spotify_client.get_playlist(event.active_playlist_id, admin_token)
    snapshot = playlist.get("snapshot_id")
    # MOD-377: items collection key is "items" today, legacy "tracks"
    items_page = playlist.get("items") or playlist.get("tracks") or {}
    meta = {
        "name": playlist.get("name"),
        "public": playlist.get("public"),
        "total_tracks": items_page.get("total"),
    }
    result = await sync_playlist_from_spotify(db, spotify_client, event, admin_token)
    # D-529: meta + snapshot are stored in ONE short write transaction AFTER the
    # item pagination - no write lock is held across the network awaits above.
    # D-567: the synchronous write runs in the threadpool, not inline on the event loop
    from fastapi.concurrency import run_in_threadpool

    def _finish() -> None:
        _store_playlist_meta(db, event.id, meta)
        if snapshot is not None:
            _store_snapshot(db, event.id, snapshot)
        db.commit()

    await run_in_threadpool(_finish)
    return result


# --- Shuffle (MOD-399, D-089) ---

SHUFFLE_CHUNK_SIZE = 100  # Spotify limit: max 100 URIs per replace/add request


def _shuffle_marker_key(event_id: int) -> str:
    return f"shuffle_pending_{event_id}"


def _get_shuffle_marker(db: Session, event_id: int) -> dict | None:
    from ..models import AppSetting

    row = db.get(AppSetting, _shuffle_marker_key(event_id))
    if row is None:
        return None
    try:
        return json.loads(row.value)
    except ValueError:
        return None


def _set_shuffle_marker(db: Session, event_id: int, marker: dict) -> None:
    from ..models import AppSetting

    key = _shuffle_marker_key(event_id)
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=json.dumps(marker, ensure_ascii=False)))
    else:
        row.value = json.dumps(marker, ensure_ascii=False)


def _clear_shuffle_marker(db: Session, event_id: int) -> None:
    from ..models import AppSetting

    row = db.get(AppSetting, _shuffle_marker_key(event_id))
    if row is not None:
        db.delete(row)


async def _transfer_shuffled_order(
    db: Session,
    spotify_client,
    event: Event,
    token: str,
    actor: User | None,
    uris: list[str],
    *,
    start_chunk: int = 0,
    mode: str = "random",
    audit_extra: dict | None = None,
) -> dict:
    """MOD-399 (D-089): transfer a complete target order with the minimal call count
    ceil(N/100): chunk 0 via one replace_items (PUT uris), every further chunk via one
    add_items with position = current list end. No get_playlist, no per-song reorder.
    On a final failure the remaining chunks are persisted in the shuffle_pending marker."""
    from ..spotify.client import SpotifyError

    n = len(uris)
    total_chunks = (n + SHUFFLE_CHUNK_SIZE - 1) // SHUFFLE_CHUNK_SIZE
    calls_used = 0
    last_snapshot = None
    try:
        for idx in range(start_chunk, total_chunks):
            chunk = uris[idx * SHUFFLE_CHUNK_SIZE:(idx + 1) * SHUFFLE_CHUNK_SIZE]
            if idx == 0:
                response = await spotify_client.replace_items(event.active_playlist_id, chunk, token)
            else:
                response = await spotify_client.add_items(event.active_playlist_id, chunk, token, position=idx * SHUFFLE_CHUNK_SIZE)
            calls_used += 1
            # D-529: no DB writes inside the network loop - the SQLite write lock must
            # never be held across an await point; snapshot/pending are written once
            # after the loop in a single short transaction
            snapshot = (response or {}).get("snapshot_id")
            if snapshot:
                last_snapshot = snapshot
    except SpotifyError as exc:
        # DB order stays shuffled; the marker carries the full target list + progress,
        # so the watchdog can finish the transfer without losing songs
        _set_shuffle_marker(db, event.id, {
            "uris": uris,
            "done_chunks": start_chunk + calls_used,
            "total_chunks": total_chunks,
        })
        if last_snapshot:
            _store_snapshot(db, event.id, last_snapshot)
        db.commit()
        return {"ok": True, "count": n, "calls_used": calls_used, "transfer_completed": False, "error": str(exc)}
    _clear_shuffle_marker(db, event.id)
    if last_snapshot:
        _store_snapshot(db, event.id, last_snapshot)
        _set_sync_pending(db, event.id)  # D-101: reconcile once after the transfer
    audit_payload = {"event_id": event.id, "count": n, "calls_used": calls_used, "transfer_completed": True,
                     "mode": mode}  # D-551: the audit entry carries the shuffle mode
    if audit_extra:
        audit_payload.update(audit_extra)  # D-557: grumpy adds its objective value as proof
    audit.log_action(
        db, "playlist_shuffle",
        audit_payload,
        actor_user_id=actor.id if actor else None,
    )
    db.commit()
    result = {"ok": True, "count": n, "calls_used": calls_used, "transfer_completed": True, "mode": mode}
    if audit_extra:
        result.update(audit_extra)
    return result


async def shuffle_playlist(db: Session, spotify_client, event: Event, token: str, actor: User | None, *, rng=None, mode: str = "random") -> dict:
    """MOD-399 (D-089) + D-551..D-557: two-phase shuffle. Phase 1 computes the DB order
    with the selected mode (services/shuffle_modes.py; "random" = plain shuffle, the only
    mode auto-shuffle uses) and commits (UI shows the new order immediately); phase 2
    transfers it to Spotify with ceil(N/100) calls (see _transfer_shuffled_order).
    `rng` is injectable for tests; an unknown mode raises PlaylistError 422."""
    import random

    from .shuffle_modes import SHUFFLE_MODES, order_for_mode, song_features

    if mode not in SHUFFLE_MODES:
        raise PlaylistError(422, "bad_mode", f"Unbekannter Shuffle-Modus: {mode}")
    songs = db.execute(
        select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist, Song.id)
    ).scalars().all()
    shuffler = rng if rng is not None else random
    feats = song_features(db, event.id, songs)
    order, extra = order_for_mode(mode, list(songs), feats, shuffler)
    for i, song in enumerate(order, start=1):
        song.position_in_playlist = i
    # flush before renumber_positions: with autoflush=False its re-query would otherwise
    # read the old DB positions and reset the shuffled order
    db.flush()
    renumber_positions(db, event.id)
    db.commit()
    uris = [f"spotify:track:{s.spotify_track_id}" for s in order]
    return await _transfer_shuffled_order(db, spotify_client, event, token, actor, uris, mode=mode, audit_extra=extra)


async def resume_pending_shuffle(db: Session, spotify_client, event: Event, token: str, actor: User | None = None) -> bool:
    """MOD-399 (D-089): watchdog path - when a shuffle_pending marker exists, transfer
    the remaining chunks of the stored target list; returns True while a marker existed."""
    marker = _get_shuffle_marker(db, event.id)
    if marker is None:
        return False
    uris = marker.get("uris") or []
    done = int(marker.get("done_chunks") or 0)
    await _transfer_shuffled_order(db, spotify_client, event, token, actor, uris, start_chunk=done)
    return True
