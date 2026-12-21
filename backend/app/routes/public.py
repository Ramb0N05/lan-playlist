"""Public read-only endpoints (ANF-050, ANF-051, ANF-053, ANF-054). Always reachable, no session."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import get_current_user, user_has_permission
from ..config import get_settings
from ..db import get_db
from ..models import AppSetting, Event, EventVolumeSchedule, Role, Song, TrackCache, User, display_name_of
from ..schemas import PublicVolumeRequest
from ..services import budget, stats
from ..services.volume import apply_volume, compute_event_minute, get_event_volume_mode, resolve_schedule_percent
from ..spotify.client import SpotifyClient, SpotifyError
from ..spotify.links import LinkParseError, parse_playlist_id

router = APIRouter(prefix="/api/public", tags=["public"])


def _active_event(db: Session) -> Event | None:
    return db.execute(select(Event).where(Event.status == "active")).scalars().first()


def _waveform_capture_available(db: Session) -> bool:
    """D-472: True when a daemon heartbeat arrived recently and reported loopback
    capture as available (loopback_available in the keep-last-known report)."""
    from ..models import PlaybackDevice
    from ..timeutil import parse_iso

    now = datetime.now(timezone.utc)
    for dev in db.execute(select(PlaybackDevice)).scalars().all():
        try:
            if dev.last_seen and (now - parse_iso(dev.last_seen)).total_seconds() <= 15:
                try:
                    report = json.loads(dev.last_report_json or "{}")
                except Exception:
                    report = {}
                return bool(report.get("loopback_available"))
        except Exception:
            continue
    return False


def _reset_mode_label(cfg) -> str:
    from ..services.reset_time import DEFAULT_RESET_MODE, RESET_MODE_LABELS

    mode = cfg.sunrise_source if cfg else DEFAULT_RESET_MODE
    return RESET_MODE_LABELS.get(mode, RESET_MODE_LABELS[DEFAULT_RESET_MODE])


@router.get("/status")
async def public_status(db: Session = Depends(get_db)):
    event = _active_event(db)
    if event is None:
        from ..version import get_version

        # D-462: day_index 0 without an active event (drives the logo motif rotation)
        return {"event": None, "current": None, "queue": [], "total_duration_ms": 0, "next_reset_ts": None, "playlist_url": None, "day_index": 0, "server_version": get_version(), "waveform_source": get_settings().waveform_source, "waveform_capture_available": None, "waveform_recording_needed": None, "volume_mode": None, "volume_schedule_percent": None}  # D-470/D-472/D-492
    songs = db.execute(
        select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist, Song.id)
    ).scalars().all()
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    roles_map = {u.id: u.role for u in db.execute(select(User)).scalars().all()}
    # B3: display names per internal role name (badges show these, never the internal name)
    role_display_names = {r.name: r.display_name for r in db.execute(select(Role)).scalars().all()}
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
    watchdog_raw = db.get(AppSetting, "watchdog_last")
    watchdog = json.loads(watchdog_raw.value) if watchdog_raw else {}
    # merged playback state (daemon primary, watchdog fallback); DB-only, never calls the Spotify API
    from ..services.playback import backfill_audio_features, backfill_cover_300, backfill_cover_urls, build_current_playback_state
    from ..services.volume import current_volume_percent

    playback_state = build_current_playback_state(db)
    from ..routes import device as _device_routes  # D-521: last_latency_ms for current.latency_ms
    # B4: lazy backfill of cover_url_300 for cache rows still NULL (one get_track per
    # affected track, quota/throttle-aware, mocked in tests); afterwards read the caches
    await backfill_cover_300(db, [s.spotify_track_id for s in songs] + [playback_state.get("track_id")])
    # D-513: same lazy backfill for cover_urls (all album images, source of the large cover)
    await backfill_cover_urls(db, [s.spotify_track_id for s in songs] + [playback_state.get("track_id")])
    # D-515/D-518: same lazy backfill for track_key/track_mode (audio-features, 403 ->
    # sentinel) - ONLY in waveform_source mode "api"; in "daemon" mode the tonality comes
    # from the daemon's own analysis and no audio-features call is ever triggered
    if get_settings().waveform_source == "api":
        await backfill_audio_features(db, [s.spotify_track_id for s in songs] + [playback_state.get("track_id")])
    # MOD-383: full cache map for covers and the DB-only display fallback
    caches = {c.spotify_track_id: c for c in db.execute(select(TrackCache)).scalars().all()}
    covers = {tid: c.cover_url for tid, c in caches.items()}
    covers_300 = {tid: c.cover_url_300 for tid, c in caches.items()}
    from ..services.playlist import large_cover_url

    covers_large = {tid: large_cover_url(c) for tid, c in caches.items()}
    from ..services.playback import compute_queue_state

    current = None
    if playback_state["title"]:
        track_id = playback_state["track_id"]
        duration_ms = playback_state["duration_ms"]
        if duration_ms is None and track_id:
            # MOD-353: last fallback of the duration chain - Song -> TrackCache are
            # already tried inside build_current_playback_state; on a cache miss exactly
            # one Spotify get_track happens here, then the value comes from the cache
            # (NFR-005: the 5 s status poll never repeats the API call)
            from ..services.playback import resolve_current_track

            resolved = await resolve_current_track(db, track_id)
            if resolved is not None:
                duration_ms = resolved["duration_ms"]
        current = {
            "title": playback_state["title"],
            "artist": playback_state["artist"],
            "spotify_track_id": track_id,
            "song_id": playback_state["song_id"],  # MOD-385: internal Song id for the queue highlight
            "position": playback_state["position"],
            "duration_ms": duration_ms or 0,
            "added_by": users.get(playback_state["added_by_user_id"]) if playback_state["added_by_user_id"] else None,
            # D-466: role fields for the current-song line badge logic (same as monitoring)
            "added_by_role": roles_map.get(playback_state["added_by_user_id"]) if playback_state["added_by_user_id"] else None,
            "added_by_role_display_name": role_display_names.get(roles_map.get(playback_state["added_by_user_id"])) if playback_state["added_by_user_id"] else None,
            "privileged": playback_state["song_id"] is not None and playback_state["added_by_user_id"] is None,
            "progress_ms": playback_state["position_ms"] or 0,
            "position_ms": playback_state["position_ms"],
            "is_playing": playback_state["is_playing"],
            "paused": playback_state["paused"],
            "observed_at": playback_state["observed_at"],
            "latency_ms": _device_routes.last_latency_ms(),  # D-521: measured transport delay of the last beat
            "source": playback_state["source"],
            "track_id": track_id,
            "cover_url": (covers.get(track_id) if track_id else None) or playback_state["cover_url"],
            "cover_url_300": (covers_300.get(track_id) if track_id else None) or playback_state.get("cover_url_300"),  # block 6
            "cover_url_large": (covers_large.get(track_id) if track_id else None) or playback_state.get("cover_url_large"),  # D-513
            "queue_state": compute_queue_state(db, playback_state, watchdog),  # MOD-364: identical classification as monitoring
            "waveform_record_mode": None,  # D-544: null outside daemon mode, overwritten below
        }
        # D-472/D-484: live waveform fields for the current song (mode "daemon" only) -
        # the stateless status poll carries the confirmed 100 ms stereo blocks so far
        if get_settings().waveform_source == "daemon" and track_id:
            from ..services import waveform_recording

            live = waveform_recording.live_waveform(db, event.id, track_id)
            current["waveform_recording_status"] = live["status"]
            # D-503 (aendert D-498): waveform_blocks_collected is the frontier of the
            # CURRENT play (highest block index delivered in this play + 1), not the
            # length of the whole stored row - otherwise a complete wave would pin the
            # displayed position at the song end. Without a recording session (e.g.
            # after a backend restart) it is 0 and the floor is inactive.
            from ..routes import device as _device_routes

            sess = _device_routes._wf_sessions.get((event.id, track_id))
            current["waveform_blocks_collected"] = int(sess["frontier"]) if sess is not None else 0
            current["waveform_live"] = live["values"]
            current["waveform_bpm"] = live["bpm"]  # D-499: live BPM of the current song
            current["waveform_energy"] = live["energy"]  # D-549: live energy score of the current song (None without data)
            current["waveform_flags"] = live["flags"]  # D-570: live per-block feature flags of the current song (None = no flag data)
            # D-544: recording mode of the current song - the active session's mode
            # (D-531 restart-safe); without a session the mode of the recording row
            current["waveform_record_mode"] = (
                sess["mode"] if sess is not None else waveform_recording.recording_mode(waveform_recording.get_recording(db, event.id, track_id))
            )
        # D-515/D-518/D-519: {key, mode} of the current song - in mode "api" from the
        # Spotify audio-features cache; in "daemon" mode from the daemon-reported
        # recording values (set_analysis)
        from ..services.playback import track_key_of

        if get_settings().waveform_source == "api":
            current["waveform_key"] = track_key_of(caches.get(track_id))
        else:
            from ..services import waveform_recording as _wr

            current["waveform_key"] = _wr.recording_key(db, event.id, track_id) if track_id else None
    from ..services.playlist import song_display_fields

    queue = []
    # B4: removed songs (played songs that left the Spotify playlist) are appended at
    # the end with removed=true and position=null; only active songs carry positions
    active_songs = [s for s in songs if s.removed_at is None]
    removed_songs = sorted((s for s in songs if s.removed_at is not None), key=lambda s: s.removed_at or "")
    for s in [*active_songs, *removed_songs]:
        # MOD-383: display fallback chain - Song values, else TrackCache, else the track id
        title, artist, duration_ms = song_display_fields(s, caches.get(s.spotify_track_id))
        queue.append({
            "position": s.position_in_playlist if s.removed_at is None else None,
            "removed": s.removed_at is not None,  # B4
            "removed_at": s.removed_at,  # B4
            "title": title,
            "artist": artist,
            "duration_ms": duration_ms,
            "spotify_track_id": s.spotify_track_id,
            "song_id": s.id,  # MOD-385
            "added_by": users.get(s.added_by_user_id) if s.added_by_user_id else None,
            "added_by_role": roles_map.get(s.added_by_user_id) if s.added_by_user_id else None,
            "added_by_role_display_name": role_display_names.get(roles_map[s.added_by_user_id]) if s.added_by_user_id and s.added_by_user_id in roles_map else None,  # B3
            "privileged": s.added_by_user_id is None,
            "added_at": s.added_at,  # B1: timestamp of the add, shown on the public queue
            "cover_url": covers.get(s.spotify_track_id),
            "cover_url_300": covers_300.get(s.spotify_track_id),  # D-458: 300px variant for the detail dialog cover
            "cover_url_large": covers_large.get(s.spotify_track_id),  # D-513: large source (smallest > 300 px) for the large covers
        })
    from ..version import get_version

    # D-492: adaptive-polling hint - null outside daemon mode; in daemon mode false
    # without a current song, else needs_recording of the current track (missing row or
    # status growing|partial|invalidated -> true)
    recording_needed = None
    if get_settings().waveform_source == "daemon":
        from ..services import waveform_recording

        if current is None or not current.get("spotify_track_id"):
            recording_needed = False
        else:
            recording_needed = waveform_recording.needs_recording(db, event.id, current["spotify_track_id"])

    # volume mode of the active event + the currently interpolated schedule value
    volume_mode = get_event_volume_mode(db, event)
    volume_schedule_percent = None
    if volume_mode == "schedule":
        points = [
            (row.minute_of_day, row.percent)
            for row in db.execute(select(EventVolumeSchedule).where(EventVolumeSchedule.event_id == event.id)).scalars().all()
        ]
        volume_schedule_percent = resolve_schedule_percent(points, compute_event_minute(event, datetime.now(timezone.utc)))
    next_reset = budget.next_sunrise_ts(db, event.id)
    # D-462: current event day index (1-based, like the budget day) for the logo rotation
    applied_row = db.get(AppSetting, f"sunrise_applied_{event.id}")
    day_index = max(1, int(applied_row.value)) if applied_row and applied_row.value else 1
    try:
        playlist_id = parse_playlist_id(event.active_playlist_id)
    except LinkParseError:
        playlist_id = event.active_playlist_id
    return {
        "event": {"id": event.id, "name": event.name, "status": event.status, "timezone": event.timezone},
        "current": current,
        "day_index": day_index,  # D-462
        "queue": queue,
        "total_duration_ms": sum(q["duration_ms"] for q in queue if not q.get("removed")),  # MOD-383 + B4: active songs only
        "next_reset_ts": next_reset,
        "playlist_url": f"https://open.spotify.com/playlist/{playlist_id}",
        "default_role": default_role_name,
        "current_track_id": playback_state["track_id"] if current else watchdog.get("current_track"),
        # B5: volume_percent follows the configured volume channel (webapi/daemon_os/
        # daemon_spotify), read on demand with a 5 s cache; 50 only as fallback
        "volume_percent": await current_volume_percent(db, watchdog),
        "volume_mode": volume_mode,
        "volume_schedule_percent": volume_schedule_percent,
        "active_device_name": watchdog.get("active_device_name"),
        "foreign_context": bool(watchdog.get("foreign_context")),
        "sunrise_source": cfg.sunrise_source if cfg else "sunrise",  # block 12: reset mode key kept
        "reset_mode_label": _reset_mode_label(cfg),  # block 10: label of the configured reset mode
        "server_version": get_version(),
        "waveform_source": get_settings().waveform_source,  # D-470: off|api|daemon, frontend picks the render mode
        # D-472: daemon-mode hint state - False when the daemon is offline or has no loopback access
        "waveform_capture_available": _waveform_capture_available(db) if get_settings().waveform_source == "daemon" else None,
        "waveform_recording_needed": recording_needed,  # D-492
    }


def _optional_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    """Session user when logged in, None otherwise (never 401 - the public volume
    endpoint allows anonymous access depending on the event's volume mode)."""
    try:
        return get_current_user(request, db)
    except HTTPException:
        return None


@router.post("/playback/volume")
async def public_set_volume(payload: PublicVolumeRequest, request: Request, db: Session = Depends(get_db)):
    """Set the volume from the public page. Mode everyone: anyone; mode admin: only
    logged-in users with controls.volume; mode schedule: read-only (403)."""
    event = _active_event(db)
    if event is None:
        raise HTTPException(409, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    user = _optional_user(request, db)
    mode = get_event_volume_mode(db, event)
    if mode == "schedule":
        raise HTTPException(403, {"error": {"code": "volume_mode_schedule", "message": "Lautstärke wird automatisch nach Zeitplan gesetzt"}})
    if mode == "admin" and not (user is not None and user_has_permission(db, user, "controls.volume")):
        raise HTTPException(403, {"error": {"code": "volume_mode_restricted", "message": "Nur Admins dürfen die Lautstärke ändern"}})
    try:
        return await apply_volume(db, payload.percent, user.id if user else None, "public", SpotifyClient())
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})


def _live_snapshot(db: Session) -> dict:
    """D-506: the snapshot sent as the first SSE event after connect - position,
    playing state, observed_at plus the live waveform fields (waveform_live values,
    blocks_collected as the play frontier, waveform_bpm) of the current song."""
    from ..services.playback import build_current_playback_state
    from ..routes import device as _device_routes

    state = build_current_playback_state(db)
    snap = {
        "position_ms": state.get("position_ms"),
        "is_playing": bool(state.get("is_playing")),
        "observed_at": state.get("observed_at"),
        "latency_ms": _device_routes.last_latency_ms(),  # D-521
        "track_id": state.get("track_id"),
        # D-509: track identity, same fields the position events carry
        "spotify_track_id": state.get("track_id"),
        "song_id": state.get("song_id"),
        "waveform_live": {},
        "blocks_collected": 0,
        "waveform_bpm": None,
        "waveform_energy": None,  # D-549: live energy score of the current song (daemon mode)
        "waveform_flags": None,  # D-570: live per-block feature flags (null = no flag data / outside daemon mode)
        "waveform_record_mode": None,  # D-544: null outside daemon mode, overwritten below
        "waveform_events": _device_routes.last_waveform_events(),  # D-599: latest daemon events (position/state changes)
    }
    event = _active_event(db)
    if event is not None and get_settings().waveform_source == "daemon" and state.get("track_id"):
        from ..services import waveform_recording

        live = waveform_recording.live_waveform(db, event.id, state["track_id"])
        sess = _device_routes._wf_sessions.get((event.id, state["track_id"]))
        snap["waveform_live"] = live["values"]
        # D-503: blocks_collected is the frontier of the current play (0 without session)
        snap["blocks_collected"] = int(sess["frontier"]) if sess is not None else 0
        snap["waveform_bpm"] = live["bpm"]
        snap["waveform_energy"] = live["energy"]  # D-549: live energy score
        snap["waveform_flags"] = live["flags"]  # D-570: live feature flags (None = no flag data)
        # D-544: session mode (D-531 restart-safe), else the recording row's mode
        snap["waveform_record_mode"] = (
            sess["mode"] if sess is not None else waveform_recording.recording_mode(waveform_recording.get_recording(db, event.id, state["track_id"]))
        )
        from ..services import waveform_recording as _wr

        snap["waveform_key"] = _wr.recording_key(db, event.id, state["track_id"])  # D-519: daemon-reported
    # D-515/D-518: in mode "api" the key comes from Spotify audio-features
    if get_settings().waveform_source == "api" and state.get("track_id"):
        from ..services.playback import track_key_of

        snap["waveform_key"] = track_key_of(db.get(TrackCache, state["track_id"]))
    return snap


@router.get("/status/stream")
async def public_status_stream(db: Session = Depends(get_db)):
    """D-506: SSE stream (text/event-stream, public-readable in the LAN like /status,
    R-02) for live data of the current song. First event is a full snapshot
    (position_ms, is_playing, observed_at, waveform_live, blocks_collected as the
    play frontier, waveform_bpm); afterwards a "position" event per heartbeat beat
    and a "blocks" event with new waveform samples as delta; a ping comment line at
    least every SSE_PING_SEC seconds.

    B11: the DB session is NOT held for the stream lifetime (that exhausted the
    connection pool) - it is closed right after the snapshot, so the pooled
    connection is released before the stream loop; the stream itself runs purely
    on the live hub and needs no DB session."""
    from fastapi.concurrency import run_in_threadpool

    from ..services import live as live_hub

    loop = asyncio.get_running_loop()
    q = live_hub.subscribe(loop)

    snapshot = await run_in_threadpool(_live_snapshot, db)
    db.close()  # B11: release the pooled connection before streaming (no DB in the loop)

    async def gen():
        try:
            yield live_hub.format_event("snapshot", snapshot)
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=live_hub.SSE_PING_SEC)
                    yield item
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            live_hub.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@router.get("/stats")
def public_stats(db: Session = Depends(get_db)):
    return stats.public_stats(db, _active_event(db))


@router.get("/waveforms")
def public_waveforms(ids: str = "", db: Session = Depends(get_db)):
    """D-453: DB-only waveform buckets - map track_id -> 300 ints (0..255), only rows
    with status "ok". Never calls the Spotify API."""
    from ..models import TrackWaveform

    out: dict[str, list] = {}
    bpms: dict[str, float | None] = {}  # D-499: BPM per daemon recording (daemon mode only)
    keys: dict[str, dict | None] = {}  # D-515/D-518: {key, mode} per track (api mode only)
    complete: dict[str, bool] = {}  # D-536: complete flag per track (daemon mode only)
    invalidated: dict[str, bool] = {}  # D-623: invalidated flag per track (daemon mode only)
    energies: dict[str, int | None] = {}  # D-549: energy score per daemon recording (daemon mode only)
    flags: dict[str, dict[str, list[str]] | None] = {}  # D-570: per-block feature flags per daemon recording (None = no flag data, daemon mode only)
    track_ids = [t.strip() for t in (ids or "").split(",") if t.strip()][:200]
    for tid in track_ids:
        row = db.get(TrackWaveform, tid)
        if row is not None and row.status == "ok" and row.buckets:
            try:
                out[tid] = json.loads(row.buckets)
            except Exception:
                continue
    # D-472/D-484: in mode "daemon" the finished daemon recordings (complete|partial)
    # are served here as 100 ms stereo values (entry i = 100 ms slot i, [l, r] raw
    # 0..1 floats, None-padded up to the highest recorded block so partial
    # recordings keep their offset, D-481; legacy 1 s rows are upsampled 10x)
    if get_settings().waveform_source == "daemon":
        from ..services import waveform_recording

        event = _active_event(db)
        if event is not None:
            missing = [t for t in track_ids if t not in out]
            out.update(waveform_recording.recordings_map(db, event.id, missing))
            bpms = waveform_recording.recordings_bpm(db, event.id, track_ids)  # D-499/D-519: daemon-reported
            keys = waveform_recording.recordings_keys(db, event.id, track_ids)  # D-519: daemon-reported keys map
            complete = waveform_recording.recordings_complete(db, event.id, track_ids)  # D-536: coverage == 1.0 per track
            invalidated = waveform_recording.recordings_invalidated(db, event.id, track_ids)  # D-623: re-record pending
            energies = waveform_recording.recordings_energies(db, event.id, track_ids)  # D-549: energy scores
            flags = waveform_recording.recordings_flags(db, event.id, track_ids)  # D-570: feature flags (None per track without flag data)
    # D-515/D-518: in mode "api" the keys map comes from Spotify audio-features
    if get_settings().waveform_source == "api":
        from ..services.playback import track_key_of

        caches = {c.spotify_track_id: c for c in db.execute(select(TrackCache)).scalars().all()}
        keys = {t: track_key_of(caches.get(t)) for t in track_ids}
    return {"waveforms": out, "bpms": bpms, "keys": keys, "complete": complete, "invalidated": invalidated, "energies": energies, "flags": flags}  # D-536/D-549/D-570/D-623: maps empty in api/off mode


@router.get("/waveforms/{track_id}/export")
def public_waveform_export(track_id: str, db: Session = Depends(get_db)):
    """D-584: DB-only JSON export of one song's waveform recording - the raw 100 ms
    blocks (seconds), the full measurement history (analysis_history, incl. per-block
    block history and flags), the feature flags and all stored metrics of the
    TrackWaveformRecording row. Never calls the Spotify API. Daemon mode only;
    404 without a recording row (also outside daemon mode)."""
    from fastapi import HTTPException

    if get_settings().waveform_source != "daemon":
        raise HTTPException(status_code=404, detail={"error": {"code": "no_recording", "message": "Keine Aufnahme vorhanden"}})
    from ..services import waveform_recording

    event = _active_event(db)
    row = waveform_recording.get_recording(db, event.id, track_id) if event is not None else None
    if row is None:
        raise HTTPException(status_code=404, detail={"error": {"code": "no_recording", "message": "Keine Aufnahme vorhanden"}})

    def _loads(raw):
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    return {
        "spotify_track_id": track_id,
        "event_id": event.id,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "duration_ms": row.duration_ms,
        "status": row.status,
        "block_ms": row.block_ms,
        "recording_plays": row.recording_plays,
        "revalidation_pending": row.revalidation_pending,
        "noise_pending_count": row.noise_pending_count,
        "bpm": row.bpm,
        "track_key": row.track_key,
        "track_mode": row.track_mode,
        "median_dbfs": row.median_dbfs,
        "dynamics_db": row.dynamics_db,
        "silence_share": row.silence_share,
        "energy_score": row.energy_score,
        "intro_peak_db": row.intro_peak_db,
        "values": _loads(row.seconds),
        "analysis_history": _loads(row.analysis_history),
        "feature_flags": _loads(row.feature_flags),
    }


@router.get("/stats/charts")
def public_stats_charts(db: Session = Depends(get_db)):
    """Aggregate chart data for the public page: songs per user (no budgets), adds per day
    and plays per song (block 7: counted from PlayHistory - one row per recognized
    playback start, not per title occurrence in the playlist). E2: plays_per_song
    counts only fully played songs (daemon-confirmed seconds cover >= threshold of the
    song duration); partial_plays_per_song counts plays with >= 1 confirmed second
    below the threshold. Both list EVERY song of the event, value 0 included."""
    from collections import Counter

    event = _active_event(db)
    if event is None:
        return {"per_user": [], "adds_per_day": [], "plays_per_song": [], "partial_plays_per_song": []}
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
    from ..models import AuditLog, PlayHistory

    adds = Counter()
    for a in db.execute(select(AuditLog).where(AuditLog.action.in_(["song_add", "song_add_override"]))).scalars().all():
        payload = json.loads(a.payload_json)
        if payload.get("event_id") == event.id:
            adds[a.ts[:10]] += 1
    # block 7 + C2 + E2: plays per song from PlayHistory (one row per playback start /
    # track change); EVERY song of the active event is listed, plays=0 included,
    # sorted by plays descending then playlist position ascending (no cap).
    # E2: only daemon-confirmed full plays count in plays_per_song; plays with at
    # least one confirmed second below the threshold land in partial_plays_per_song
    from ..services.playlist import song_display_fields

    caches = {c.spotify_track_id: c for c in db.execute(select(TrackCache)).scalars().all()}
    # D-457: plays/partial-plays come from the persistent counters - they list every
    # track of the event with a counter (including tracks no longer in the queue, with
    # their last known title/position) plus all current queue songs, 0 included
    from ..models import SongPlayCounter

    counters = {
        c.spotify_track_id: c
        for c in db.execute(select(SongPlayCounter).where(SongPlayCounter.event_id == event.id)).scalars().all()
    }
    entries: dict[str, dict] = {}
    for s in songs:
        title, _, _ = song_display_fields(s, caches.get(s.spotify_track_id))
        # R6/B4: removed songs carry removed=true and position=null - only active
        # songs are numbered, so positions never appear twice
        entries[s.spotify_track_id] = {
            "title": title,
            "position": s.position_in_playlist if s.removed_at is None else None,
            "removed": s.removed_at is not None,
            "plays": 0,
            "partial": 0,
        }
    for tid, c in counters.items():
        entry = entries.get(tid)
        if entry is None:
            # track no longer in the queue: last known title, no position, removed
            entry = {"title": c.last_title or tid, "position": None, "removed": True, "plays": 0, "partial": 0}
            entries[tid] = entry
        entry["plays"] = c.plays
        entry["partial"] = c.partial_plays

    def _chart_rows(value_key: str) -> list[dict]:
        # sorted by count descending then playlist position ascending (removed entries
        # without position sort last; no cap)
        ordered = sorted(entries.values(), key=lambda e: (-e[value_key], e["position"] is None, e["position"] or 0))
        return [{"title": e["title"], "plays": e[value_key], "position": e["position"], "removed": e["removed"]} for e in ordered]

    return {
        "per_user": [{"name": n, "songs": c, "minutes": minutes.get(n, 0)} for n, c in per_user.most_common()],
        "adds_per_day": [{"day": d, "count": c} for d, c in sorted(adds.items())],
        "plays_per_song": _chart_rows("plays"),
        "partial_plays_per_song": _chart_rows("partial"),
    }


@router.get("/songs/{song_id}/play-info")
def public_song_play_info(song_id: int, db: Session = Depends(get_db)):
    """D-457/D-465: DB-only play info for one song - never calls the Spotify API.
    Returns {plays, partial_plays, last_plays (up to 3 started_at, descending), eta_ms}.
    eta_ms (D-465, cyclic queue): with c = position of the currently playing song,
    rem = duration_ms - position_ms of the current song, t = target position,
    N = highest queue position:
      - no current song: eta = sum of duration_ms of positions 1..t-1
      - t > c: eta = rem + sum of positions c+1..t-1
      - t <= c (incl. t == c): eta = rem + sum of positions c+1..N + positions 1..t-1
        (t == c: exactly the total queue runtime minus position_ms)
      - target not in the active event's queue -> null."""
    from fastapi import HTTPException

    from ..models import PlayHistory, SongPlayCounter
    from ..services.playback import build_current_playback_state

    song = db.get(Song, song_id)
    if song is None:
        raise HTTPException(status_code=404, detail={"code": "unknown_song", "message": "Unbekannter Song"})
    counter = db.get(SongPlayCounter, (song.event_id, song.spotify_track_id))
    last_plays = list(db.execute(
        select(PlayHistory.started_at)
        .where(PlayHistory.song_id == song.id)
        .order_by(PlayHistory.started_at.desc(), PlayHistory.id.desc())
        .limit(3)
    ).scalars().all())
    event = _active_event(db)
    eta_ms = None
    if event is not None and song.event_id == event.id:
        state = build_current_playback_state(db)
        # D-465: the queue is cyclic - wrap around from the last position to position 1
        queue_durations = {
            s.position_in_playlist: (s.duration_ms or 0)
            for s in db.execute(
                select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist, Song.id)
            ).scalars().all()
        }
        target_pos = song.position_in_playlist
        if state.get("title"):
            remaining_ms = max(0, (state.get("duration_ms") or 0) - (state.get("position_ms") or 0))
            current_pos = state.get("position") or 0
        else:
            remaining_ms = 0
            current_pos = 0
        if target_pos > current_pos:
            eta_ms = remaining_ms + sum(d for p, d in queue_durations.items() if current_pos < p < target_pos)
        else:
            eta_ms = (
                remaining_ms
                + sum(d for p, d in queue_durations.items() if p > current_pos)
                + sum(d for p, d in queue_durations.items() if 0 < p < target_pos)
            )
    return {
        "plays": counter.plays if counter else 0,
        "partial_plays": counter.partial_plays if counter else 0,
        "last_plays": last_plays,
        "eta_ms": eta_ms,
    }
