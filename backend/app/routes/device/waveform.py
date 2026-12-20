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
from ...models import Event, PlaybackDevice, Song, TrackCache
from ...services import logstore
from ...services.playback import hash_token, match_daemon_track
from ...timeutil import utcnow_iso

logger = logging.getLogger(__name__)


REPEAT_JUMP_BACK_MS = 5000


_last_latency_ms: dict[int, float] = {}


def last_latency_ms() -> float | None:
    """D-521: the most recently measured heartbeat transport delay (None before the first)."""
    return next(reversed(_last_latency_ms.values())) if _last_latency_ms else None


_last_waveform_events: list[dict] = []


WAVEFORM_EVENTS_KEEP = 50


def last_waveform_events() -> list[dict]:
    """D-599: the most recent waveform_events entries (oldest first, bounded)."""
    return list(_last_waveform_events)


def _compute_latency_ms(position_ts, rtt_ms, offset_ms, received_at, get_state_ms=None) -> float | None:
    """D-521/D-525: transport delay of one beat in ms - the daemon's position observation
    timestamp (its wall clock, corrected by the measured clock offset) to this handler's
    receive time, minus half the RTT. D-525: the measured duration of the daemon's
    get_state() call is ADDED - the position was observed during that call, so the full
    chain daemon-observation -> backend receive is covered. Clamped to 0..5000 ms."""
    try:
        pos_ts = float(position_ts)
    except (TypeError, ValueError):
        return None
    received_ts = received_at.timestamp()
    try:
        offset = float(offset_ms or 0.0) / 1000.0
        rtt = float(rtt_ms or 0.0) / 2.0
        gs = float(get_state_ms or 0.0)
    except (TypeError, ValueError):
        offset, rtt, gs = 0.0, 0.0, 0.0
    latency = (received_ts - (pos_ts + offset)) * 1000.0 - rtt + gs
    return max(0.0, min(5000.0, latency))


_wf_sessions: dict[tuple[int, str], dict] = {}


def _end_wf_play(db: Session, event_id: int, track_id: str, duration_ms: int, final_analysis: dict | None = None) -> None:
    """D-497 (aendert D-560): a play of this track ended - evaluate the play's samples
    against the A3 silence/noise criteria; a silent/noise play is discarded entirely
    (stored values stay, the play does not count as a recording play), otherwise the
    play is counted (recording_plays + 1) and a full_revalidation play is compared
    block-by-block against the stored values (apply_revalidation). final_analysis is
    the daemon's end-of-play evaluation of THIS track; together with the session's
    pre-play baseline snapshot it feeds the D-560 pending=0 clear gate inside
    apply_revalidation (which runs after apply_final_analysis in the same heartbeat)."""
    from ...services import waveform_recording

    sess = _wf_sessions.pop((event_id, track_id), None)
    if sess is None:
        waveform_recording.finalize_recording(db, event_id, track_id, duration_ms)
        return
    levels = list(sess.get("levels", {}).values())
    if waveform_recording.is_silent_or_noise(levels):
        # C2: discard every sample this play delivered; previously stored values stay
        waveform_recording.discard_blocks(db, event_id, track_id, sess.get("new", ()))
    else:
        if sess.get("mode") == "full_revalidation":
            waveform_recording.apply_revalidation(
                db, event_id, track_id, sess.get("samples", []),
                final_analysis=final_analysis, baseline=sess.get("baseline"),
                feature_flags=sess.get("flags", []),  # D-570: majority merge at play end
            )
        waveform_recording.bump_recording_plays(db, event_id, track_id)
    waveform_recording.finalize_recording(db, event_id, track_id, duration_ms)


def _track_duration_ms(db: Session, song: Song) -> int:
    """Duration chain for the recording request: Song row -> TrackCache."""
    if song.duration_ms:
        return int(song.duration_ms)
    cache = db.get(TrackCache, song.spotify_track_id)
    return int(cache.duration_ms) if cache is not None and cache.duration_ms else 0

