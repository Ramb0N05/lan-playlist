"""D-472: storage and merge logic for daemon-recorded waveforms (mode "daemon").

The daemon captures one RMS value per second of the loopback stream and transports
(since the last waveform_ack) pairs (second_index, value) inside the heartbeat.
Seconds are indexed via progress_ms on the daemon, so seeks land in the right
second. Merge rules: double-sends deduplicate (same second_index keeps its first
value - a seek backwards never overwrites existing values), the row is event-scoped
(PK event_id+spotify_track_id) and finalized on track change/stop to "complete"
when the collected seconds cover the full duration, else "partial".
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import TrackWaveformRecording
from ..timeutil import to_iso

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def get_recording(db: Session, event_id: int, track_id: str) -> TrackWaveformRecording | None:
    return db.get(TrackWaveformRecording, (event_id, track_id))


def _load_seconds(row: TrackWaveformRecording) -> dict[int, float]:
    try:
        raw = json.loads(row.seconds or "{}")
    except Exception:
        return {}
    out: dict[int, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                out[int(k)] = float(v)
            except (TypeError, ValueError):
                continue
    return out


def _save_seconds(row: TrackWaveformRecording, seconds: dict[int, float], now: datetime) -> None:
    row.seconds = json.dumps({str(k): seconds[k] for k in sorted(seconds)}, separators=(",", ":"))
    row.updated_at = to_iso(now)


def merge_samples(db: Session, event_id: int, track_id: str, duration_ms: int, samples: list, now: datetime | None = None) -> int:
    """Merge (second_index, value) pairs into the recording; returns the waveform_ack
    (highest second_index handled, -1 for an empty list). Existing seconds are never
    overwritten (dedup + seek-back protection)."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        row = TrackWaveformRecording(
            event_id=event_id, spotify_track_id=track_id, seconds="{}", duration_ms=duration_ms or 0,
            status="growing", created_at=to_iso(now), updated_at=to_iso(now),
        )
        db.add(row)
    seconds = _load_seconds(row)
    ack = -1
    for sample in samples or []:
        idx = value = None
        if isinstance(sample, (list, tuple)) and len(sample) >= 2:
            idx, value = sample[0], sample[1]
        elif isinstance(sample, dict):
            idx = sample.get("second_index", sample.get("index"))
            value = sample.get("value")
        try:
            idx = int(idx)
            value = float(value)
        except (TypeError, ValueError):
            continue
        ack = max(ack, idx)
        if idx not in seconds:  # first write wins: no duplicate buckets, no seek-back overwrite
            seconds[idx] = value
    if duration_ms:
        row.duration_ms = int(duration_ms)
    if seconds:
        row.status = "growing"
    _save_seconds(row, seconds, now)
    db.flush()
    return ack


def finalize_recording(db: Session, event_id: int, track_id: str, duration_ms: int | None = None, now: datetime | None = None) -> str | None:
    """Finalize a growing recording on track change/stop: "complete" when the
    collected seconds cover the duration (seconds*1000 >= duration_ms), else
    "partial". Returns the final status (None when no row exists)."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return None
    if duration_ms:
        row.duration_ms = int(duration_ms)
    seconds = _load_seconds(row)
    covered_ms = len(seconds) * 1000
    row.status = "complete" if row.duration_ms > 0 and covered_ms >= row.duration_ms else "partial"
    row.updated_at = to_iso(now)
    db.flush()
    return row.status


def needs_recording(db: Session, event_id: int, track_id: str) -> bool:
    """The backend asks the daemon to (continue) recording when no row exists or
    the existing row is not complete yet (partial -> supplement on replay, growing
    -> keep the request alive across daemon restarts); a complete waveform is never
    re-recorded."""
    row = get_recording(db, event_id, track_id)
    return row is None or row.status != "complete"


def recording_values(row: TrackWaveformRecording) -> list[float | None]:
    """Per-second RMS values ordered by second index (bar i = second i). D-481: the list
    is padded with None up to the highest recorded second, so a recording that started
    mid-song (e.g. at second 30) keeps its offset after a reload - the leading nulls
    render as gaps (D-473), they never slide the wave to the card start."""
    seconds = _load_seconds(row)
    if not seconds:
        return []
    top = max(seconds)
    return [seconds.get(k) for k in range(top + 1)]


def live_waveform(db: Session, event_id: int, track_id: str) -> dict:
    """Stateless live read for /api/public/status: collected seconds plus the
    compact values of the current (possibly still growing) recording."""
    row = get_recording(db, event_id, track_id)
    if row is None:
        return {"status": None, "seconds_collected": 0, "values": {}}
    seconds = _load_seconds(row)
    return {
        "status": row.status,
        "seconds_collected": len(seconds),
        "values": {str(k): seconds[k] for k in sorted(seconds)},
    }


def recordings_map(db: Session, event_id: int, track_ids: list[str]) -> dict[str, list[float | None]]:
    """Complete read path for mode "daemon": per-second values (None-padded up to the
    highest recorded second, D-481) for every track with a finished (complete|partial)
    recording of the active event."""
    out: dict[str, list[float | None]] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
            TrackWaveformRecording.status.in_(["complete", "partial"]),
        )
    ).scalars().all()
    for row in rows:
        out[row.spotify_track_id] = recording_values(row)
    return out


def delete_event_recordings(db: Session, event_id: int) -> int:
    """Cleanup hook: drop the event-scoped recording rows when an event ends."""
    rows = db.execute(select(TrackWaveformRecording).where(TrackWaveformRecording.event_id == event_id)).scalars().all()
    n = len(rows)
    for row in rows:
        db.delete(row)
    db.flush()
    if n:
        logger.info("deleted %d waveform recording rows of archived event %s", n, event_id)
    return n
