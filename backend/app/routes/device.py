"""Daemon -> app heartbeat (ANF-107). Bearer auth with device token, no session."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..models import Event, PlaybackDevice, Song, TrackCache
from ..services import logstore
from ..services.playback import hash_token, match_daemon_track
from ..timeutil import utcnow_iso

router = APIRouter(prefix="/api/device", tags=["device"])


@router.post("/heartbeat")
def heartbeat(payload: dict, db: Session = Depends(get_db), x_device_token: str | None = Header(default=None)):
    if not x_device_token:
        raise HTTPException(401, {"error": {"code": "no_token", "message": "Device-Token fehlt"}})
    token_hash = hash_token(x_device_token)
    device = db.execute(select(PlaybackDevice).where(PlaybackDevice.device_token_hash == token_hash)).scalar_one_or_none()
    if device is None:
        raise HTTPException(401, {"error": {"code": "bad_token", "message": "Device-Token ungültig (ANF-080)"}})
    if "playback" not in payload:
        raise HTTPException(422, {"error": {"code": "missing_playback", "message": "Heartbeat ohne playback-Feld (leichtes Payload muss playback enthalten)"}})
    device.last_seen = utcnow_iso()
    device.spotify_process_status = payload.get("spotify_process_status")
    # MOD-130: daemon log entries are stored separately (dedup by boot_id+seq),
    # NOT merged into last_report_json (no keep-last-known for logs)
    log_entries = payload.pop("log", None)
    log_ack = None
    if isinstance(log_entries, list) and log_entries:
        log_ack = logstore.record_daemon_logs(device.id, log_entries)
    # D-472: waveform samples travel like the log entries - popped before the
    # keep-last-known merge so they never land in last_report_json
    waveform_samples = payload.pop("waveform_samples", None)
    # keep-last-known: heavy fields missing from a light beat keep their last values
    previous: dict = {}
    if device.last_report_json:
        try:
            previous = json.loads(device.last_report_json)
        except Exception:
            previous = {}
    merged = {**previous, **payload}
    device.last_report_json = json.dumps(merged, ensure_ascii=False)
    if payload.get("listener_address"):
        device.listener_address = payload["listener_address"]
    new_playback = payload.get("playback") or {}
    prev_playback = previous.get("playback") or {}
    song_changed = bool(new_playback.get("title")) and (
        new_playback.get("title"), new_playback.get("artist"), bool(new_playback.get("playing"))
    ) != (prev_playback.get("title"), prev_playback.get("artist"), bool(prev_playback.get("playing")))
    # C1: daemon-primary play counting - a fresh heartbeat with playing=true and a song
    # change records the playback start server-side (observed_via="daemon"), before the
    # commit; the marker last_play_start_{event_id} in record_play_observation keeps the
    # web_api fallback in watchdog_tick from double-counting the same start
    if new_playback.get("playing") and new_playback.get("title"):
        from ..scheduler.jobs import record_daemon_play_seconds, record_play_observation

        event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
        if event is not None:
            song = match_daemon_track(db, event.id, new_playback.get("title"), new_playback.get("artist"))
            if song is not None:
                if song_changed:
                    record_play_observation(db, event.id, song.spotify_track_id, observed_via="daemon")
                # E2: only daemon reports confirm seconds; the covered song seconds of
                # consecutive reports (same track, playing, advancing position_ms) are
                # credited one by one to the current PlayHistory row
                same_track = (prev_playback.get("title"), prev_playback.get("artist")) == (new_playback.get("title"), new_playback.get("artist"))
                prev_pos = prev_playback.get("position_ms") if same_track and prev_playback.get("playing") else 0
                record_daemon_play_seconds(db, event.id, song.spotify_track_id, prev_pos, new_playback.get("position_ms"))
    # D-472: daemon-recorded waveform (mode "daemon" only) - merge samples, ack them,
    # finalize on track change/stop, request recording when data is missing
    waveform_ack = None
    record_request = None
    if get_settings().waveform_source == "daemon":
        from ..services import waveform_recording

        wf_event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
        wf_song = None
        if wf_event is not None and new_playback.get("title"):
            wf_song = match_daemon_track(db, wf_event.id, new_playback.get("title"), new_playback.get("artist"))
        if wf_event is not None and wf_song is not None:
            wf_duration = _track_duration_ms(db, wf_song)
            if isinstance(waveform_samples, list) and waveform_samples:
                waveform_ack = waveform_recording.merge_samples(db, wf_event.id, wf_song.spotify_track_id, wf_duration, waveform_samples)
            if song_changed or not new_playback.get("playing"):
                prev_song = None
                if prev_playback.get("title"):
                    prev_song = match_daemon_track(db, wf_event.id, prev_playback.get("title"), prev_playback.get("artist"))
                if prev_song is not None and prev_song.spotify_track_id != wf_song.spotify_track_id:
                    waveform_recording.finalize_recording(db, wf_event.id, prev_song.spotify_track_id, _track_duration_ms(db, prev_song))
                if not new_playback.get("playing"):
                    waveform_recording.finalize_recording(db, wf_event.id, wf_song.spotify_track_id, wf_duration)
            if waveform_recording.needs_recording(db, wf_event.id, wf_song.spotify_track_id):
                # D-493: the request also carries the currently missing block indices in
                # the window [current_block, current_block + 100] so the daemon captures
                # exactly those blocks (refetch of gaps); refreshed with every heartbeat
                try:
                    cur_block = max(0, int(float(new_playback.get("position_ms") or 0) // 100))
                except (TypeError, ValueError):
                    cur_block = 0
                record_request = {
                    "spotify_track_id": wf_song.spotify_track_id,
                    "duration_ms": wf_duration,
                    "missing_blocks": waveform_recording.missing_blocks(db, wf_event.id, wf_song.spotify_track_id, cur_block),
                }
    db.commit()
    # MOD-357: a changed playback title/artist (song change) triggers an immediate
    # watchdog tick in the background (own DB session, in-flight guarded), so the
    # context check (foreign_context, manual queue) follows within seconds instead
    # of waiting for the next scheduled tick; the heartbeat path never blocks
    if song_changed:
        from ..scheduler.jobs import request_watchdog_tick

        request_watchdog_tick()
    # C5: a fresh daemon report with shuffle=true triggers the immediate auto-disable
    # in the background (same non-blocking pattern as MOD-357); the due-check (global
    # flag on + at most one attempt per 30 s) runs here, the heartbeat never blocks
    if new_playback.get("shuffle"):
        from ..scheduler import jobs as jobs_mod

        if jobs_mod.shuffle_disable_due(db):
            jobs_mod.request_shuffle_disable()
    if "audio_devices" not in merged:
        # ask the daemon for the heavy payload on its next beat
        raise HTTPException(409, {"error": {"code": "heavy_payload_requested", "message": "Schweres Payload (audio_devices) anfordern"}})
    response = {"ok": True, "server_time": utcnow_iso()}
    if log_ack is not None:
        response["log_ack"] = log_ack  # MOD-130: daemon deletes confirmed entries
    if waveform_ack is not None:
        response["waveform_ack"] = waveform_ack  # D-472: daemon deletes confirmed samples
    if record_request is not None:
        response["waveform_record_requested"] = record_request  # D-472: ask the daemon to record this track
    return response


def _track_duration_ms(db: Session, song: Song) -> int:
    """Duration chain for the recording request: Song row -> TrackCache."""
    if song.duration_ms:
        return int(song.duration_ms)
    cache = db.get(TrackCache, song.spotify_track_id)
    return int(cache.duration_ms) if cache is not None and cache.duration_ms else 0
