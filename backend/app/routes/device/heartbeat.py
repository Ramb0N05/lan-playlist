"""Daemon -> app heartbeat (ANF-107). Bearer auth with device token, no session."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...config import get_settings
from ...db import get_db
from ...models import Event, PlaybackDevice, Song, TrackCache, TrackWaveformRecording
from ...services import logstore
from ...services.playback import hash_token, match_daemon_track
from ...timeutil import utcnow_iso

from .waveform import *  # sibling (split module)
from .logs import *  # sibling (split module)
from .waveform import _last_latency_ms  # sibling private name (split module)
from .waveform import _last_waveform_events  # sibling private name (split module)
from .waveform import _compute_latency_ms  # sibling private name (split module)
from .waveform import _wf_sessions  # sibling private name (split module)
from .waveform import _end_wf_play  # sibling private name (split module)
from .waveform import _track_duration_ms  # sibling private name (split module)
from .logs import _waveform_ack_mode  # sibling private name (split module)
from .logs import _wf_ack_pending  # sibling private name (split module)
from . import router  # package router from __init__

logger = logging.getLogger("lan-playlist")


def _process_heartbeat_writes(db: Session, work: dict) -> dict | None:
    """D-567: the heavy write side of a heartbeat (daemon log insert, play observation,
    confirmed seconds, waveform session updates + merges, final_analysis/
    apply_revalidation) in short BEGIN IMMEDIATE transactions via db.write_txn, so a
    concurrent watchdog tick, playlist sync or add_song can never make the heartbeat
    fail with "database is locked". Runs on its own short session in a background task
    on the main loop in production, or inline on the request session in tests (no main
    loop). Returns {"delta": <SSE "blocks" delta or None>, "finalized": [...]} to
    publish after the commit - "finalized" (D-633) lists the tracks whose play ended
    in this beat as {"spotify_track_id", "status"} for the "waveform_finalized" SSE."""
    from ...db import write_txn
    from ...scheduler.jobs import record_daemon_play_seconds, record_play_observation
    from ...services import waveform_recording

    finalized: list[dict] = []

    # MOD-130: daemon log entries (dedup by boot_id+seq) - own short write transaction
    log_work = work.get("log")
    if log_work is not None:
        write_txn(db, lambda s: logstore.record_daemon_logs(log_work["device_id"], log_work["entries"]))
    # C1/E2: daemon-primary play counting + confirmed seconds
    play = work.get("play")
    if play:
        def _play_writes(s: Session) -> None:
            if play.get("song_changed"):
                record_play_observation(s, play["event_id"], play["track_id"], observed_via="daemon")
            prev_pos = play["prev_pos"] if play["same_track"] else 0
            record_daemon_play_seconds(s, play["event_id"], play["track_id"], prev_pos, play["position_ms"])

        write_txn(db, _play_writes)
    # D-472/D-545/D-524: daemon-recorded waveform bookkeeping (mode "daemon" only)
    wf = work.get("waveform")
    if wf is None:
        return None  # caller publishes nothing
    # D-612: the ack slot rides with the work - marked ok=True only after the merge
    # transaction COMMITTED (write_txn returned), ok=False on any failure
    ack_slot = wf.get("ack_slot")

    def _wf_writes(s: Session) -> dict | None:
        delta = None
        wf_event_id = wf["event_id"]
        prev_playback = wf["prev_playback"]
        new_playback = wf["new_playback"]
        waveform_samples = wf["waveform_samples"]
        waveform_samples_prev = wf["waveform_samples_prev"]
        hb_final_analysis = wf["final_analysis"]
        hb_track_key, hb_track_mode, hb_bpm = wf["track_key"], wf["track_mode"], wf["bpm"]
        feature_flags = wf.get("feature_flags")  # D-570: evaluated per-block flags (absent for old daemons)
        song_changed = wf["song_changed"]
        if isinstance(waveform_samples_prev, list) and waveform_samples_prev and prev_playback.get("title"):
            # D-545: the previous track's pending end blocks (waveform_samples_prev) are
            # assigned via the previous playback report (same matching as final_analysis)
            # and merged into the PREVIOUS track's row HERE - before the
            # "song_changed or not playing" branch below calls _end_wf_play for that track,
            # so the tail counts for the A3 evaluation, apply_revalidation, play counting
            # and finalize (a full raster can reach "complete" thanks to the tail)
            prev_matched = match_daemon_track(s, wf_event_id, prev_playback.get("title"), prev_playback.get("artist"))
            if prev_matched is not None:
                prev_track = prev_matched.spotify_track_id
                prev_duration = _track_duration_ms(s, prev_matched)
                prev_row = waveform_recording.get_recording(s, wf_event_id, prev_track)
                grid = prev_row.block_ms if prev_row is not None and prev_row.block_ms else waveform_recording.BLOCK_MS
                expected = waveform_recording.expected_block_count(prev_duration, grid)
                prev_sess = _wf_sessions.get((wf_event_id, prev_track))
                prev_filtered: list = []
                for idx, pair in waveform_recording.parse_samples(waveform_samples_prev):
                    if expected > 0 and not 0 <= idx < expected:
                        continue  # anchor extrapolation beyond the song end / silence / next track's start - dropped, must not extend the stored wave
                    prev_filtered.append([idx, pair])
                    if prev_sess is not None:
                        prev_sess["levels"][idx] = waveform_recording.block_level(pair)
                        if prev_sess.get("mode") == "full_revalidation":
                            # dedup per block index: a re-delivery after a lost beat must not
                            # enter the measurement history twice
                            if all(sx[0] != idx for sx in prev_sess["samples"]):
                                prev_sess["samples"].append([idx, pair])
                        if idx not in prev_sess["existing"]:
                            prev_sess["new"].add(idx)
                        prev_sess["frontier"] = max(prev_sess["frontier"], idx + 1)
                if prev_filtered:
                    # upsert semantics of merge_samples unchanged (first write wins); NO SSE
                    # "blocks" delta for prev samples - the frontend would patch them into the
                    # live override of the NEW current song; the updated wave of the
                    # previous song reaches the UI via the stored values on the next refetch
                    waveform_recording.merge_samples(s, wf_event_id, prev_track, prev_duration, prev_filtered)
        if isinstance(hb_final_analysis, dict) and prev_playback.get("title"):
            # D-524/D-535: the daemon's final values land on the PREVIOUS song's recording row;
            # the per-mode lifecycle (initial stores, partial_refetch ignores, full_revalidation
            # compares against the pre-play baseline snapshot) decides what happens to them
            prev_matched = match_daemon_track(s, wf_event_id, prev_playback.get("title"), prev_playback.get("artist"))
            if prev_matched is not None:
                prev_sess = _wf_sessions.get((wf_event_id, prev_matched.spotify_track_id))
                prev_row = waveform_recording.get_recording(s, wf_event_id, prev_matched.spotify_track_id)
                prev_mode = prev_sess.get("mode") if prev_sess is not None else waveform_recording.recording_mode(prev_row)
                baseline = prev_sess.get("baseline") if prev_sess is not None else None
                waveform_recording.apply_final_analysis(
                    s, wf_event_id, prev_matched.spotify_track_id, hb_final_analysis, prev_mode, baseline,
                )
        wf_song = None
        if new_playback.get("title"):
            wf_song = match_daemon_track(s, wf_event_id, new_playback.get("title"), new_playback.get("artist"))
        if wf_song is not None:
            wf_duration = _track_duration_ms(s, wf_song)
            wf_track = wf_song.spotify_track_id
            wf_row = waveform_recording.get_recording(s, wf_event_id, wf_track)
            wf_mode = waveform_recording.recording_mode(wf_row)
            # D-508: a seamless repeat of the same song keeps the (playing, title,
            # artist) key unchanged, so song_changed stays False - detect it via the
            # position jump back (> REPEAT_JUMP_BACK_MS) and reset the play frontier
            repeat_play = False
            if not song_changed and new_playback.get("playing") and prev_playback.get("playing") and prev_playback.get("title"):
                same_track = (prev_playback.get("title"), prev_playback.get("artist")) == (new_playback.get("title"), new_playback.get("artist"))
                if same_track:
                    try:
                        jump_back = float(prev_playback.get("position_ms") or 0) - float(new_playback.get("position_ms") or 0)
                    except (TypeError, ValueError):
                        jump_back = 0.0
                    repeat_play = jump_back > REPEAT_JUMP_BACK_MS
            # D-634: a REAL track change (title/artist differ - not a mere playing flip,
            # which also sets song_changed because playing is part of the beat key) opens
            # the session even when playing=false (transition phase at song end), so
            # D-592 samples merge from the first playing beat on; the mode comes from the
            # row as before
            title_changed = bool(new_playback.get("title")) and (
                (prev_playback.get("title"), prev_playback.get("artist"))
                != (new_playback.get("title"), new_playback.get("artist"))
            )
            if ((song_changed or repeat_play) and new_playback.get("playing")) or title_changed:
                if repeat_play:
                    # D-508: the previous play of this track ends before the repeat starts
                    _end_wf_play(s, wf_event_id, wf_track, wf_duration, final_analysis=hb_final_analysis if isinstance(hb_final_analysis, dict) else None)
                if wf_row is not None and wf_row.status == "invalidated":
                    # D-522: a new recording of an invalidated song begins -> the old wave
                    # is dropped NOW (recordings_map/live_waveform stop serving it), the
                    # card shows only the new blocks from the next status read on
                    waveform_recording.reset_recording_for_rerecord(s, wf_event_id, wf_track)
                # D-497: a new play of this track begins -> open its recording session
                # D-503: "frontier" tracks the highest block index delivered in THIS
                # play + 1 - the position floor of the status endpoint is derived from
                # it, not from the length of the whole stored row
                # D-535: "baseline" snapshots track_key/track_mode/bpm at session opening -
                # the pre-play values the full_revalidation play-end comparison runs against
                # (live values overwrite the row during the play)
                _wf_sessions[(wf_event_id, wf_track)] = {
                    "mode": wf_mode,
                    "existing": waveform_recording.block_indices(wf_row),
                    "new": set(),
                    "levels": {},
                    "samples": [],
                    "flags": [],  # D-597: ALL (idx, [flags]) measurements of this play - per-block majority at play end
                    "frontier": 0,
                    "baseline": {
                        "track_key": wf_row.track_key if wf_row is not None else None,
                        "track_mode": wf_row.track_mode if wf_row is not None else None,
                        "bpm": wf_row.bpm if wf_row is not None else None,
                    },
                }
            elif new_playback.get("playing") and (wf_event_id, wf_track) not in _wf_sessions:
                # D-531: backend restart (or any lost session) mid-play - the first beat
                # of the still-running play rebuilds the session from the row state, so
                # frontier/blocks_collected, the SSE blocks delta, play counting and the
                # A3 silence/noise evaluation keep working for the rest of the play;
                # D-535: the baseline snapshot is rebuilt from the row state as well
                _wf_sessions[(wf_event_id, wf_track)] = {
                    "mode": wf_mode,
                    "existing": waveform_recording.block_indices(wf_row),
                    "new": set(),
                    "levels": {},
                    "samples": [],
                    "flags": [],  # D-597: ALL (idx, [flags]) measurements of this play - per-block majority at play end
                    "frontier": 0,
                    "baseline": {
                        "track_key": wf_row.track_key if wf_row is not None else None,
                        "track_mode": wf_row.track_mode if wf_row is not None else None,
                        "bpm": wf_row.bpm if wf_row is not None else None,
                    },
                }
            if isinstance(waveform_samples, list) and waveform_samples:
                sess = _wf_sessions.get((wf_event_id, wf_track))
                if sess is not None:
                    # session bookkeeping always runs (frontier D-503, levels for the A3
                    # evaluation at play end) - even for a complete row (mode None)
                    for idx, pair in waveform_recording.parse_samples(waveform_samples):
                        if idx not in sess["existing"]:
                            sess["new"].add(idx)
                        if sess["mode"] == "full_revalidation":
                            # D-497: additionally hold the raw samples; they are compared
                            # against the stored values block-by-block at play end
                            sess["samples"].append([idx, pair])
                        sess["levels"][idx] = waveform_recording.block_level(pair)
                        sess["frontier"] = max(sess["frontier"], idx + 1)  # D-503
                # D-592: the daemon sends samples on every beat while playing (D-591) -
                # merge them into the row ONLY with an active recording session (mode not
                # None); without a session / without a recording need the batch is
                # discarded server-side (still acked via waveform_ack in the response),
                # so a complete row never flips back to growing
                if sess is not None and sess.get("mode") is not None:
                    # D-522: EVERY mode merges into the row immediately and acks - live wave
                    # grows during the play, the SSE blocks delta is published and the daemon
                    # deletes confirmed samples (full_revalidation previously held everything
                    # in the session only: no merge, no ack, no delta until play end)
                    waveform_recording.merge_samples(s, wf_event_id, wf_track, wf_duration, waveform_samples)
                    # D-636: the delta carries the track identity - the frontend must never
                    # merge blocks of the previous song into the new current song's live wave
                    delta = {"samples": waveform_samples, "blocks_collected": int(sess["frontier"]), "spotify_track_id": wf_track}
            if isinstance(feature_flags, list) and feature_flags:
                # D-570/D-592: live per-block feature flags - only with an active recording
                # session (D-591 sends flags whenever playing; unrequested ones are discarded
                # like the samples): deduped into the session (first write wins per block
                # index within the play, used by the full_revalidation majority merge at play
                # end), merged into the row (first write wins) and published with the SSE
                # blocks delta so live waves render the flags
                sess = _wf_sessions.get((wf_event_id, wf_track))
                if sess is not None and sess.get("mode") is not None:
                    for idx, fl in waveform_recording.parse_feature_flags(feature_flags):
                        # D-597: keep every delivered measurement of this play (the daemon
                        # aggregates per block over all covering windows, D-597); the
                        # revalidation majority merge at play end sees them all
                        sess["flags"].append([idx, fl])
                    waveform_recording.merge_feature_flags(s, wf_event_id, wf_track, feature_flags)
                    if delta is None:
                        delta = {
                            "samples": waveform_samples if isinstance(waveform_samples, list) else [],
                            "blocks_collected": int(sess["frontier"]),
                            "spotify_track_id": wf_track,  # D-636: track identity of the delta
                        }
                    delta["feature_flags"] = feature_flags
            if hb_track_key is not None or hb_track_mode is not None or hb_bpm is not None:
                # D-629 (aendert D-592): daemon-reported analysis values are stored whenever
                # this track needs recording - also WITHOUT an open session (the first beats
                # of a play, before the session opens), so tonality/BPM are captured from the
                # very beginning. A complete row (mode None) and a partial_refetch play still
                # never overwrite the stored values (D-535/D-592)
                sess = _wf_sessions.get((wf_event_id, wf_track))
                sess_mode = sess.get("mode") if sess is not None else wf_mode
                if sess_mode is not None and sess_mode != "partial_refetch":
                    # D-519: store the daemon-reported evaluated values on the recording row
                    # and publish them with the blocks delta so the frontend updates live
                    waveform_recording.set_analysis(s, wf_event_id, wf_track, hb_track_key, hb_track_mode, hb_bpm)
                    delta = {
                        "samples": waveform_samples if isinstance(waveform_samples, list) else [],
                        "blocks_collected": int(sess["frontier"]) if sess is not None else 0,
                        "spotify_track_id": wf_track,  # D-636: track identity of the delta
                        "track_key": hb_track_key,
                        "track_mode": hb_track_mode,
                        "bpm": hb_bpm,
                    }
                elif sess is not None and sess["mode"] == "partial_refetch":
                    # D-535: a partial_refetch (or gap refetch) play must change NEITHER
                    # the stored tonality/BPM NOR the published SSE delta - the display
                    # keeps the stored values; only the blocks delta (samples) goes out
                    if delta is None:
                        delta = {
                            "samples": waveform_samples if isinstance(waveform_samples, list) else [],
                            "blocks_collected": int(sess["frontier"]),
                            "spotify_track_id": wf_track,  # D-636: track identity of the delta
                        }
                if delta is not None and isinstance(feature_flags, list) and feature_flags:
                    delta["feature_flags"] = feature_flags  # D-570: keep the flags in the delta
            # D-573: every blocks delta also carries the live energy score recomputed by
            # merge_samples/_apply_metrics (D-549), so the frontend updates waveform_energy
            # during the play without a reload or song change
            if delta is not None:
                wf_energy_row = waveform_recording.get_recording(s, wf_event_id, wf_track)
                delta["energy"] = wf_energy_row.energy_score if wf_energy_row is not None else None
            if song_changed or not new_playback.get("playing"):
                prev_song = None
                if prev_playback.get("title"):
                    prev_song = match_daemon_track(s, wf_event_id, prev_playback.get("title"), prev_playback.get("artist"))
                if prev_song is not None and prev_song.spotify_track_id != wf_song.spotify_track_id:
                    # D-560: the final_analysis of the previous track feeds its R1 pending gate
                    _end_wf_play(s, wf_event_id, prev_song.spotify_track_id, _track_duration_ms(s, prev_song),
                                 final_analysis=hb_final_analysis if isinstance(hb_final_analysis, dict) else None)
                    prev_row = waveform_recording.get_recording(s, wf_event_id, prev_song.spotify_track_id)
                    # D-633: report the ended play for the "waveform_finalized" SSE so the
                    # frontend refetches the previous song's (now final) waveform batch
                    finalized.append({"spotify_track_id": prev_song.spotify_track_id,
                                      "status": prev_row.status if prev_row is not None else None})
                elif song_changed and prev_playback.get("title"):
                    # D-633: the previous playback matched no song - finalize stale "growing"
                    # rows anyway (warn-logged), so no row stays growing forever and stops
                    # being served by recordings_map; the new track's row is left alone
                    logger.warning(
                        "D-633: previous playback %r/%r matched no song - finalizing stale growing recordings of event %s",
                        prev_playback.get("title"), prev_playback.get("artist"), wf_event_id,
                    )
                    stale_rows = s.execute(select(TrackWaveformRecording).where(
                        TrackWaveformRecording.event_id == wf_event_id,
                        TrackWaveformRecording.status == "growing",
                        TrackWaveformRecording.spotify_track_id != wf_track,
                    )).scalars().all()
                    for stale_row in stale_rows:
                        waveform_recording.finalize_recording(s, wf_event_id, stale_row.spotify_track_id)
                        finalized.append({"spotify_track_id": stale_row.spotify_track_id, "status": stale_row.status})
                if not new_playback.get("playing") and not title_changed:
                    # D-634: only a real stop/pause of the SAME song ends its play - on a
                    # real track change (title_changed, possibly playing=false in the
                    # transition phase) the just-opened session of the new track stays open
                    _end_wf_play(s, wf_event_id, wf_song.spotify_track_id, wf_duration,
                                 final_analysis=hb_final_analysis if isinstance(hb_final_analysis, dict) else None)
                    ended_row = waveform_recording.get_recording(s, wf_event_id, wf_song.spotify_track_id)
                    finalized.append({"spotify_track_id": wf_song.spotify_track_id,
                                      "status": ended_row.status if ended_row is not None else None})
        return delta

    try:
        delta = write_txn(db, _wf_writes)
    except Exception:
        if ack_slot is not None:
            ack_slot["ok"] = False  # D-612: merge failed -> the batch is NOT acked
        raise
    if ack_slot is not None:
        ack_slot["ok"] = True  # D-612: merge committed -> the batch may be acked
    return {"delta": delta, "finalized": finalized}


_HEARTBEAT_BG_WAIT_SEC = 30

# B3: bounded wait for the immediate get_state call on a song change
_IMMEDIATE_STATE_WAIT_SEC = 2


def _immediate_daemon_state(device_id: int) -> dict | None:
    """B3: ask the daemon for its current state immediately (get_state command, no beat
    interval) - used on a song change so the merged report is fresh. The daemon's
    get_state response is flat (playing/title/artist/... at the top level of "state"),
    while the heartbeat report nests playback under "playback" - the flat state is
    mapped to {"playback": ...} here so the merge in the caller applies. The call runs
    on its own short DB session, never on the request session across thread boundaries.
    Bounded wait; on any failure None is returned and the regular beat stays the fallback."""
    import asyncio
    import concurrent.futures
    import logging

    from ...db import get_session_factory
    from ...scheduler import jobs as jobs_mod
    from ...services.playback.daemon_client import daemon_action

    logger = logging.getLogger("lan-playlist")
    session = get_session_factory()()
    try:
        if jobs_mod.main_loop_running():
            loop = jobs_mod.main_loop()
            fut = asyncio.run_coroutine_threadsafe(daemon_action(session, device_id, "get_state", None), loop)
            result = fut.result(timeout=_IMMEDIATE_STATE_WAIT_SEC)
        else:
            # tests (no main loop): run inline on a fresh loop in this worker thread
            result = asyncio.run(daemon_action(session, device_id, "get_state", None))
    except Exception:
        logger.warning("B3: immediate get_state failed for device %s", device_id)
        return None
    finally:
        session.close()
    if isinstance(result, dict) and result.get("ok"):
        state = result.get("state")
        if isinstance(state, dict) and state.get("title"):
            return {"playback": state}
    return None


def _dispatch_heartbeat_writes(db: Session, work: dict) -> None:
    """D-567: run the heavy heartbeat writes off the request path with their own short
    session - on the main loop as a background task (the sync DB sections run via
    run_in_threadpool, so the main loop stays free for GET endpoints and the SSE stream),
    or inline on the request session when no main loop runs (tests). Either way the
    writes use short BEGIN IMMEDIATE transactions (db.write_txn), so a concurrent
    watchdog tick, playlist sync or add_song can never make the heartbeat fail with
    "database is locked"."""
    import asyncio
    import concurrent.futures
    import logging

    from fastapi.concurrency import run_in_threadpool

    from ...scheduler import jobs as jobs_mod

    logger = logging.getLogger("lan-playlist")
    if jobs_mod.main_loop_running():
        loop = jobs_mod.main_loop()

        async def _bg() -> None:
            # the request session is handed off: the calling worker thread is parked in
            # .result() below, so the session is never used concurrently; the sync DB
            # work itself runs in the threadpool and never blocks the main loop
            try:
                result = await run_in_threadpool(_process_heartbeat_writes, db, work)
                if result is not None:
                    from ...services import live as live_hub

                    try:
                        if result["delta"] is not None:
                            live_hub.publish("blocks", result["delta"])
                        # D-633: a play of another track ended and committed -> tell the
                        # stream so the frontend refetches that track's final waveform
                        for fin in result["finalized"]:
                            live_hub.publish("waveform_finalized", fin)
                    except Exception:
                        pass  # never let the live stream break the background task
            except Exception:
                logger.exception("heartbeat background writes failed")

        try:
            asyncio.run_coroutine_threadsafe(_bg(), loop).result(timeout=_HEARTBEAT_BG_WAIT_SEC)
        except concurrent.futures.TimeoutError:
            logger.warning("heartbeat background writes did not finish within %ss - answering anyway", _HEARTBEAT_BG_WAIT_SEC)
        except Exception:
            logger.exception("heartbeat background write task failed")
    else:
        result = _process_heartbeat_writes(db, work)
        if result is not None:
            from ...services import live as live_hub

            try:
                if result["delta"] is not None:
                    live_hub.publish("blocks", result["delta"])
                for fin in result["finalized"]:
                    live_hub.publish("waveform_finalized", fin)
            except Exception:
                pass  # never let the live stream break the heartbeat


@router.post("/heartbeat")
def heartbeat(payload: dict, db: Session = Depends(get_db), x_device_token: str | None = Header(default=None)):
    # D-567: the heartbeat answers immediately - only cheap reads and one short
    # device-row write (BEGIN IMMEDIATE + retry) run on the request session; all heavy
    # writes (daemon logs, play observation, confirmed seconds, waveform merges,
    # final_analysis) are dispatched via _dispatch_heartbeat_writes
    if not x_device_token:
        raise HTTPException(401, {"error": {"code": "no_token", "message": "Device-Token fehlt"}})
    token_hash = hash_token(x_device_token)
    device = db.execute(select(PlaybackDevice).where(PlaybackDevice.device_token_hash == token_hash)).scalar_one_or_none()
    if device is None:
        raise HTTPException(401, {"error": {"code": "bad_token", "message": "Device-Token ungültig (ANF-080)"}})
    if "playback" not in payload:
        raise HTTPException(422, {"error": {"code": "missing_playback", "message": "Heartbeat ohne playback-Feld (leichtes Payload muss playback enthalten)"}})
    received_at = datetime.now(timezone.utc)
    # MOD-130: daemon log entries are stored separately (dedup by boot_id+seq), NOT
    # merged into last_report_json (no keep-last-known for logs); the insert happens in
    # the background write, the ack is computed from the payload itself (the same value
    # record_daemon_logs returns: the highest integer seq of the batch)
    log_entries = payload.pop("log", None)
    log_ack = None
    if isinstance(log_entries, list) and log_entries:
        log_ack = max((e.get("seq") for e in log_entries if isinstance(e, dict) and isinstance(e.get("seq"), int)), default=0)
    # D-472: waveform samples travel like the log entries - popped before the
    # keep-last-known merge so they never land in last_report_json
    waveform_samples = payload.pop("waveform_samples", None)
    # D-545: the previous track's pending end blocks - popped the same way; the batch is
    # acked whenever the field was present (also without a match or on errors), so the
    # daemon never resends it endlessly
    waveform_samples_prev = payload.pop("waveform_samples_prev", None)
    waveform_ack_prev = True if waveform_samples_prev is not None else None
    # D-519: the daemon transports ONLY the evaluated analysis values (key/mode/bpm),
    # never PCM or spectral data - popped like the samples, stored on the recording row
    hb_track_key = payload.pop("track_key", None)
    hb_track_mode = payload.pop("track_mode", None)
    hb_bpm = payload.pop("bpm", None)
    # D-570: the daemon transports ONLY the evaluated per-block feature flags
    # (block_index, [flag, ...]) - popped like the samples, stored on the recording row
    hb_feature_flags = payload.pop("feature_flags", None)
    # D-599: the daemon's event list since its last beat (position/track_change/pause/
    # play/shuffle/loop) - popped like the samples (transient), kept for the SSE snapshot
    # and published as its own SSE event for the live display
    hb_waveform_events = payload.pop("waveform_events", None)
    if isinstance(hb_waveform_events, list) and hb_waveform_events:
        for ev in hb_waveform_events:
            if isinstance(ev, dict):
                entry = dict(ev)
                entry["received_at"] = utcnow_iso()
                _last_waveform_events.append(entry)
        del _last_waveform_events[:-WAVEFORM_EVENTS_KEEP]
    # D-521: latency measurement fields (position observation timestamp + previous beat's
    # RTT/clock offset) - popped like the samples, used for the per-beat transport delay
    hb_position_ts = payload.pop("position_ts", None)
    hb_rtt_ms = payload.pop("rtt_ms", None)
    hb_offset_ms = payload.pop("offset_ms", None)
    hb_get_state_ms = payload.pop("get_state_ms", None)  # D-525: measured get_state() duration
    # D-524: end-of-song evaluated values (key/mode/bpm recomputed from the full song
    # accumulation) - sent by the daemon with the beat that observes the track change;
    # they belong to the PREVIOUS track, matched via the previous playback report
    hb_final_analysis = payload.pop("final_analysis", None)
    # D-521/D-525: per-beat transport delay incl. the get_state() duration -> SSE position event + status latency_ms
    latency_ms = _compute_latency_ms(hb_position_ts, hb_rtt_ms, hb_offset_ms, received_at, hb_get_state_ms)
    if latency_ms is not None:
        _last_latency_ms[device.id] = latency_ms
    # keep-last-known: heavy fields missing from a light beat keep their last values
    previous: dict = {}
    if device.last_report_json:
        try:
            previous = json.loads(device.last_report_json)
        except Exception:
            previous = {}
    merged = {**previous, **payload}
    new_playback = payload.get("playback") or {}
    prev_playback = previous.get("playback") or {}
    song_changed = bool(new_playback.get("title")) and (
        new_playback.get("title"), new_playback.get("artist"), bool(new_playback.get("playing"))
    ) != (prev_playback.get("title"), prev_playback.get("artist"), bool(prev_playback.get("playing")))
    # C1: daemon-primary play counting - the record_play_observation /
    # record_daemon_play_seconds writes move to the background task (D-567)
    hb_event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    # D-509: matched Song of the current playback (also while paused), used for the
    # track identity of the SSE position events
    hb_song = None
    if hb_event is not None and new_playback.get("title"):
        hb_song = match_daemon_track(db, hb_event.id, new_playback.get("title"), new_playback.get("artist"))
    # D-632: commit the device row (last_report_json) BEFORE any SSE publish - the
    # frontend refetches /api/public/status immediately after "track_change", and that
    # refetch must already see the new song (previously the publish raced the commit and
    # the stale answer could stick until the next poll)
    from ...db import write_txn

    def _device_write(s: Session) -> None:
        dev = s.execute(select(PlaybackDevice).where(PlaybackDevice.device_token_hash == token_hash)).scalar_one()
        dev.last_seen = utcnow_iso()
        dev.spotify_process_status = payload.get("spotify_process_status")
        if payload.get("daemon_version"):
            dev.daemon_version = str(payload["daemon_version"])  # D-500: persists, shown even when offline
        dev.last_report_json = json.dumps(merged, ensure_ascii=False)
        if payload.get("listener_address"):
            dev.listener_address = payload["listener_address"]

    write_txn(db, _device_write)
    if song_changed:
        # D-630/D-632: push the new song identity to the SSE stream immediately (not only
        # with the next beat's waveform_events) so the frontend switches the playhead within
        # one push instead of waiting for the next status poll/refetch round trip; published
        # AFTER the device-row commit (D-632) and BEFORE the bounded B3 immediate get_state
        # below so that wait can never delay it
        from ...services import live as _live_hub

        # D-636: the event also carries the NEW song's record mode / row status (same
        # session-else-row logic as /api/public/status), so the frontend can mark the new
        # song as recording immediately - without waiting for the next status poll - and a
        # stale poll answer can never re-import the OLD song's mode/live blocks over it
        wf_mode_now = None
        wf_status_now = None
        if get_settings().waveform_source == "daemon" and hb_event is not None and hb_song is not None:
            from ...services import waveform_recording as _wr

            _sess = _wf_sessions.get((hb_event.id, hb_song.spotify_track_id))
            _row = _wr.get_recording(db, hb_event.id, hb_song.spotify_track_id)
            wf_mode_now = _sess["mode"] if _sess is not None else _wr.recording_mode(_row)
            wf_status_now = _row.status if _row is not None else None
        try:
            _live_hub.publish("track_change", {
                "title": new_playback.get("title"),
                "artist": new_playback.get("artist"),
                "playing": bool(new_playback.get("playing")),
                "position_ms": new_playback.get("position_ms"),
                "spotify_track_id": hb_song.spotify_track_id if hb_song is not None else None,
                "song_id": hb_song.id if hb_song is not None else None,
                "observed_at": utcnow_iso(),
                "waveform_record_mode": wf_mode_now,  # D-636: record mode of the NEW song (None outside daemon mode)
                "waveform_recording_status": wf_status_now,  # D-636: row status of the NEW song
            })
        except Exception:
            pass  # never let the live stream break the heartbeat
    # B3: on a song change ask the daemon IMMEDIATELY for its current state (get_state,
    # no beat interval) and merge the fresh report, so the next /api/public/status
    # already carries the new song instead of waiting for the next beat
    if song_changed and device.listener_address:
        fresh_state = _immediate_daemon_state(device.id)
        if fresh_state and fresh_state.get("playback"):
            merged = {**merged, **fresh_state}
            new_playback = merged.get("playback") or new_playback
            write_txn(db, _device_write)  # D-632: persist the fresher merged report as well
    # D-472/D-612: response-side waveform values - record_request is read from the
    # recording row - in production BEFORE the background merge runs (the response must
    # not wait for it), in tests AFTER the inline merge (same order as the old
    # single-transaction heartbeat). waveform_ack depends on WAVEFORM_ACK_MODE (D-612):
    # dominant = legacy D-567 (highest parsed block index of the batch, immediately);
    # lazy/replay = the PREVIOUS beat's batch, acked only after its merge committed
    waveform_ack = None
    waveform_replay = False
    # R3: same-response ack allowed unless an earlier batch of this device failed to merge
    # (the ack is a watermark - it must never skip an unmerged batch)
    immediate_ack_allowed = True
    record_request = None
    wf_record_push = None  # D-516: (device_id, args) to push actively per /command on a play start
    wf_work: dict | None = None
    if get_settings().waveform_source == "daemon":
        from ...services import waveform_recording

        wf_event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
        wf_song = None
        if wf_event is not None and new_playback.get("title"):
            wf_song = match_daemon_track(db, wf_event.id, new_playback.get("title"), new_playback.get("artist"))
        if song_changed:
            # D-640: a waveform_ack index is only valid on the raster of the track whose
            # batch was received - a pending slot of the PREVIOUS track must be discarded
            # here, never delivered. This also covers a new track that matches no playlist
            # song (wf_song None), where the ack logic below does not run at all and the
            # stale slot would otherwise survive into a later beat.
            _wf_ack_pending.pop(device.id, None)
        candidate_ack = None
        if isinstance(waveform_samples, list) and waveform_samples and wf_event is not None and wf_song is not None:
            parsed = waveform_recording.parse_samples(waveform_samples)
            candidate_ack = max((idx for idx, _ in parsed), default=-1)
        ack_mode = _waveform_ack_mode()  # D-612: lazy (default) | dominant | replay
        if ack_mode == "dominant":
            # legacy D-567: ack = max parsed index of THIS batch, immediately
            waveform_ack = candidate_ack

        def _compute_record_request() -> tuple[dict | None, tuple | None]:
            """record_request + optional active push from the CURRENT row state (reads only)."""
            if wf_event is None or wf_song is None:
                return None, None
            wf_duration = _track_duration_ms(db, wf_song)
            wf_track = wf_song.spotify_track_id
            wf_row = waveform_recording.get_recording(db, wf_event.id, wf_track)
            wf_mode = waveform_recording.recording_mode(wf_row)
            # D-508: seamless-repeat detection via the position jump back (> REPEAT_JUMP_BACK_MS)
            repeat_play = False
            if not song_changed and new_playback.get("playing") and prev_playback.get("playing") and prev_playback.get("title"):
                same_track = (prev_playback.get("title"), prev_playback.get("artist")) == (new_playback.get("title"), new_playback.get("artist"))
                if same_track:
                    try:
                        jump_back = float(prev_playback.get("position_ms") or 0) - float(new_playback.get("position_ms") or 0)
                    except (TypeError, ValueError):
                        jump_back = 0.0
                    repeat_play = jump_back > REPEAT_JUMP_BACK_MS
            if not waveform_recording.needs_recording(db, wf_event.id, wf_track):
                return None, None
            # D-591: the request is the protocol-v2 object (action/scope/warmup/analysis);
            # the legacy "mode" string rides in parallel for one minor version so old
            # daemons keep working unchanged (K2 downward compatibility). D-497/D-594:
            # scope "partial" (legacy mode "partial_refetch") also carries ALL missing
            # raster indices (no window/cap since D-594) so the daemon captures exactly
            # those blocks; refreshed with every heartbeat
            req = {
                "action": "start",
                "spotify_track_id": wf_track,
                "duration_ms": wf_duration,
                "scope": "partial" if wf_mode == "partial_refetch" else "full",
                "warmup": "warm",
                "analysis": {"features": True, "bpm": True, "key": True},
                "mode": wf_mode,  # D-591: legacy field for old daemons (parallel, one minor)
            }
            if wf_mode == "partial_refetch":
                req["missing_blocks"] = waveform_recording.missing_blocks(db, wf_event.id, wf_track)  # D-594: all missing raster indices
            # D-592: A3-Gates stay server-side - when the active session's levels so far
            # already classify the play as silence/noise, tell the daemon to stop the
            # recording (action "stop"); the play-end evaluation in _end_wf_play still
            # discards the delivered samples
            sess = _wf_sessions.get((wf_event.id, wf_track))
            if sess is not None and sess.get("levels") and waveform_recording.is_silent_or_noise(list(sess["levels"].values())):
                req["action"] = "stop"
            push = None
            if song_changed or repeat_play:
                # D-516: a play start with a recording-needed waveform -> push the
                # record request actively to the daemon (fire-and-forget after commit)
                push = (device.id, dict(req))
            return req, push

        if wf_event is not None and wf_song is not None:
            wf_work = {
                "event_id": wf_event.id,
                "prev_playback": prev_playback,
                "new_playback": new_playback,
                "waveform_samples": waveform_samples,
                "waveform_samples_prev": waveform_samples_prev,
                "final_analysis": hb_final_analysis,
                "track_key": hb_track_key,
                "track_mode": hb_track_mode,
                "bpm": hb_bpm,
                "feature_flags": hb_feature_flags,  # D-570: evaluated per-block flags
                "song_changed": song_changed,
            }
            if ack_mode != "dominant":
                # D-612 lazy/replay: deliver the PREVIOUS beat's batch now (its merge ran
                # with the previous request), and park THIS batch as the pending slot -
                # it is acked with the NEXT beat iff its merge committed (ok=True)
                prev_slot = _wf_ack_pending.pop(device.id, None)
                if prev_slot is not None:
                    if prev_slot.get("ok") and isinstance(prev_slot.get("ack"), int):
                        waveform_ack = prev_slot["ack"]
                    else:
                        # R3: an earlier batch failed to merge - the ack watermark must not
                        # skip it, so THIS beat's batch is not acked in the same response
                        immediate_ack_allowed = False
                        if not prev_slot.get("ok") and ack_mode == "replay":
                            waveform_replay = True  # explicit replay marker on merge failure
                if candidate_ack is not None:
                    slot = {"ack": candidate_ack, "ok": False}
                    _wf_ack_pending[device.id] = slot
                    wf_work["ack_slot"] = slot
            from ...scheduler import jobs as jobs_mod

            if jobs_mod.main_loop_running():
                # production: answer from the pre-merge row state, the merge runs in the
                # background task - the heartbeat response never waits for it
                record_request, wf_record_push = _compute_record_request()
    # the heavy writes (daemon logs, play observation, seconds, waveform merges) - own
    # short transactions, dispatched off the request path (D-567)
    work: dict = {}
    if isinstance(log_entries, list) and log_entries:
        work["log"] = {"device_id": device.id, "entries": log_entries}
    if new_playback.get("playing") and new_playback.get("title") and hb_event is not None and hb_song is not None:
        # E2: only daemon reports confirm seconds; the covered song seconds of
        # consecutive reports (same track, playing, advancing position_ms) are
        # credited one by one to the current PlayHistory row
        same_track = (prev_playback.get("title"), prev_playback.get("artist")) == (new_playback.get("title"), new_playback.get("artist"))
        prev_pos = prev_playback.get("position_ms") if same_track and prev_playback.get("playing") else 0
        work["play"] = {
            "event_id": hb_event.id,
            "track_id": hb_song.spotify_track_id,
            "song_changed": song_changed,
            "same_track": same_track,
            "prev_pos": prev_pos,
            "position_ms": new_playback.get("position_ms"),
        }
    if wf_work is not None:
        work["waveform"] = wf_work

    # D-506/D-632: publish the position/waveform_events SSE events to all open SSE
    # connections (thread-safe; the route runs in a worker thread, the stream
    # generators live on the event loop) BEFORE the heavy writes dispatch - the
    # dispatch can block (up to _HEARTBEAT_BG_WAIT_SEC in production) and must never
    # sit in the SSE publish path; the waveform "blocks" delta and the D-633
    # "waveform_finalized" events are published by the write task after its commit
    from ...services import live as live_hub

    if isinstance(hb_waveform_events, list) and hb_waveform_events:
        # D-599: the daemon's waveform_events (position/track_change/pause/play/shuffle/
        # loop) go out as their own SSE event, so the live display reacts to state changes
        # by push instead of only by poll
        try:
            live_hub.publish("waveform_events", {"events": hb_waveform_events, "observed_at": utcnow_iso()})
        except Exception:
            pass  # never let the live stream break the heartbeat
    try:
        live_hub.publish("position", {
            "position_ms": new_playback.get("position_ms"),
            "is_playing": bool(new_playback.get("playing")),
            "observed_at": utcnow_iso(),
            # D-509: track identity - the frontend applies the event only when it matches
            # the current song, otherwise it refetches the status (a stale event must not
            # patch its position into the previous song's current object)
            "spotify_track_id": hb_song.spotify_track_id if hb_song is not None else None,
            "song_id": hb_song.id if hb_song is not None else None,
            # D-521: measured transport delay of this beat - the frontend replaces the
            # fixed lead with the smoothed value (EWMA, clamp 0..3000 ms)
            "latency_ms": _last_latency_ms.get(device.id),
        })
    except Exception:
        pass  # never let the live stream break the heartbeat
    # heavy writes: background task on the main loop (production) or inline (tests)
    if work:
        _dispatch_heartbeat_writes(db, work)
    # R3: a batch whose merge COMMITTED is acked in THIS response (no follow-up beat
    # needed - previously the last blocks of a play hung unacked at song end/stop in
    # lazy/replay mode); on merge failure in replay mode the replay marker goes out
    # immediately as well. The watermark never skips a failed earlier batch.
    if wf_work is not None and immediate_ack_allowed:
        slot = wf_work.get("ack_slot")
        if slot is not None and isinstance(slot.get("ack"), int):
            if slot.get("ok"):
                waveform_ack = max(waveform_ack if isinstance(waveform_ack, int) else -1, slot["ack"])
            elif ack_mode == "replay":
                waveform_replay = True
    if wf_work is not None and record_request is None and not jobs_mod.main_loop_running():
        # tests (no main loop): the heavy writes ran inline above, so the record request
        # is computed from the post-merge row state - same order as the old
        # single-transaction heartbeat
        record_request, wf_record_push = _compute_record_request()
    # MOD-357: a changed playback title/artist (song change) triggers an immediate
    # watchdog tick in the background (own DB session, in-flight guarded), so the
    # context check (foreign_context, manual queue) follows within seconds instead
    # of waiting for the next scheduled tick; the heartbeat path never blocks
    if song_changed:
        from ...scheduler.jobs import request_watchdog_tick

        request_watchdog_tick()
    if wf_record_push is not None:
        # D-516: play start with a recording-needed waveform -> push waveform_record to
        # the daemon now (fire-and-forget background task, never blocks the heartbeat)
        from ...scheduler.jobs import request_waveform_record_push

        request_waveform_record_push(*wf_record_push)
    # C5: a fresh daemon report with shuffle=true triggers the immediate auto-disable
    # in the background (same non-blocking pattern as MOD-357); the due-check (global
    # flag on + at most one attempt per 30 s) runs here, the heartbeat never blocks
    if new_playback.get("shuffle"):
        from ...scheduler import jobs as jobs_mod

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
    if waveform_replay:
        # D-612 replay mode: explicit marker that the previous batch's merge FAILED and
        # was not acked - old daemons ignore the unknown response field (downward compatible)
        response["waveform_replay"] = True
    if waveform_ack_prev is not None:
        response["waveform_ack_prev"] = waveform_ack_prev  # D-545: daemon empties the prev buffer
    if record_request is not None:
        response["waveform_record_requested"] = record_request  # D-472: ask the daemon to record this track
    return response

