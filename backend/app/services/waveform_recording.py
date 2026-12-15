"""D-472/D-484: storage and merge logic for daemon-recorded waveforms (mode "daemon").

The daemon captures one per-channel RMS pair [l, r] per BLOCK_MS = 100 ms block of
the loopback stream (D-484) and transports (since the last waveform_ack) pairs
(block_index, [l, r]) inside the heartbeat. Block indices are mapped via
progress_ms on the daemon, so seeks land in the right block. Merge rules:
double-sends deduplicate (same block_index keeps its first value - a seek backwards
never overwrites existing values), the row is event-scoped (PK event_id +
spotify_track_id) and finalized on track change/stop to "complete" when the
collected blocks cover the full duration (len(blocks) * block_ms >= duration_ms),
else "partial".

Legacy rows (D-484 migration: block_ms = 1000, one mono float per second) are
upsampled on read - every value is repeated 10x and upmixed to [v, v] - so all
read paths (live_waveform, recordings_map) always deliver 100 ms stereo data.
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

BLOCK_MS = 100  # D-484: capture/grid block size in ms (legacy rows: 1000)
LEGACY_BLOCK_MS = 1000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def get_recording(db: Session, event_id: int, track_id: str) -> TrackWaveformRecording | None:
    return db.get(TrackWaveformRecording, (event_id, track_id))


def _load_blocks(row: TrackWaveformRecording) -> dict[int, list[float]]:
    """block_index -> [l, r]. Legacy mono floats are upmixed to [v, v]; malformed
    entries are skipped."""
    try:
        raw = json.loads(row.seconds or "{}")
    except Exception:
        return {}
    out: dict[int, list[float]] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            if isinstance(v, (list, tuple)) and len(v) >= 2:
                try:
                    out[idx] = [float(v[0]), float(v[1])]
                except (TypeError, ValueError):
                    continue
            else:
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    continue
                out[idx] = [f, f]
    return out


def _save_blocks(row: TrackWaveformRecording, blocks: dict[int, list[float]], now: datetime) -> None:
    row.seconds = json.dumps({str(k): blocks[k] for k in sorted(blocks)}, separators=(",", ":"))
    row.updated_at = to_iso(now)


def _ensure_block_grid(row: TrackWaveformRecording) -> dict[int, list[float]]:
    """D-484: bring a row onto the 100 ms grid. A legacy row (block_ms = 1000, one
    mono float per second) is upsampled in place - every second value becomes 10
    blocks of [v, v] - so no stored data is lost when new 100 ms samples merge."""
    blocks = _load_blocks(row)
    grid = row.block_ms or LEGACY_BLOCK_MS
    if grid != BLOCK_MS:
        factor = max(1, grid // BLOCK_MS)
        expanded: dict[int, list[float]] = {}
        for idx, pair in blocks.items():
            for j in range(factor):
                expanded[idx * factor + j] = pair
        row.block_ms = BLOCK_MS
        return expanded
    return blocks


def _normalize_sample(sample) -> tuple[int, list[float]] | None:
    """Accept [idx, [l, r]] / [idx, v] list form and the dict form with both channels
    ({"block_index"|"index": idx, "value"|"channels": [l, r] | v)."""
    idx = value = None
    if isinstance(sample, (list, tuple)) and len(sample) >= 2:
        idx, value = sample[0], sample[1]
    elif isinstance(sample, dict):
        idx = sample.get("block_index", sample.get("index", sample.get("second_index")))
        value = sample.get("value", sample.get("channels"))
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return None
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return idx, [float(value[0]), float(value[1])]
        except (TypeError, ValueError):
            return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return idx, [f, f]


def merge_samples(db: Session, event_id: int, track_id: str, duration_ms: int, samples: list, now: datetime | None = None) -> int:
    """Merge (block_index, [l, r]) pairs into the recording; returns the waveform_ack
    (highest block_index handled, -1 for an empty list). Existing blocks are never
    overwritten (dedup + seek-back protection)."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        row = TrackWaveformRecording(
            event_id=event_id, spotify_track_id=track_id, seconds="{}", duration_ms=duration_ms or 0,
            status="growing", block_ms=BLOCK_MS, created_at=to_iso(now), updated_at=to_iso(now),
        )
        db.add(row)
    parsed = [p for p in (_normalize_sample(s) for s in samples or []) if p is not None]
    blocks = _ensure_block_grid(row)
    if row.status == "invalidated" and parsed:
        # D-487: the admin marked the stored wave for re-recording - the first new
        # sample delivery resets the stored values, the next recording starts at block 0
        blocks = {}
        row.block_ms = BLOCK_MS
    ack = -1
    for idx, pair in parsed:
        ack = max(ack, idx)
        if idx not in blocks:  # first write wins: no duplicate buckets, no seek-back overwrite
            blocks[idx] = pair
    if duration_ms:
        row.duration_ms = int(duration_ms)
    if blocks:
        row.status = "growing"
    _save_blocks(row, blocks, now)
    db.flush()
    return ack


def finalize_recording(db: Session, event_id: int, track_id: str, duration_ms: int | None = None, now: datetime | None = None) -> str | None:
    """Finalize a growing recording on track change/stop: "complete" when the
    collected blocks cover the duration (len(blocks) * block_ms >= duration_ms),
    else "partial". Returns the final status (None when no row exists)."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return None
    if duration_ms:
        row.duration_ms = int(duration_ms)
    blocks = _load_blocks(row)
    block_ms = row.block_ms or LEGACY_BLOCK_MS
    covered_ms = len(blocks) * block_ms
    row.status = "complete" if row.duration_ms > 0 and covered_ms >= row.duration_ms else "partial"
    row.updated_at = to_iso(now)
    db.flush()
    return row.status


def missing_blocks(db: Session, event_id: int, track_id: str, current_block: int, window_blocks: int = 100) -> list[int]:
    """D-493: the block indices the recording row still lacks inside the capture
    window [current_block, current_block + window_blocks] (100 blocks = 10 s). The
    list refreshes with every heartbeat response; gaps beyond the window stay in the
    row and are captured through the same window on the next play of the song."""
    row = get_recording(db, event_id, track_id)
    have = set(_load_blocks(row)) if row is not None else set()
    lo = max(0, int(current_block))
    return [i for i in range(lo, lo + window_blocks + 1) if i not in have]


def needs_recording(db: Session, event_id: int, track_id: str) -> bool:
    """The backend asks the daemon to (continue) recording when no row exists or
    the existing row is not complete yet (partial -> supplement on replay,
    invalidated (D-487) -> re-record from block 0, growing -> keep the request
    alive across daemon restarts); a complete waveform is never re-recorded."""
    row = get_recording(db, event_id, track_id)
    return row is None or row.status != "complete"


def recording_values(row: TrackWaveformRecording) -> list[list[float] | None]:
    """D-484: values on the normalized 100 ms stereo grid, ordered by block position
    (entry i = 100 ms slot i, [l, r]). D-481: the list is padded with None up to the
    highest recorded block, so a recording that started mid-song keeps its offset
    after a reload - the leading nulls render as gaps, they never slide the wave to
    the card start. Legacy rows (block_ms = 1000) are upsampled 10x and upmixed."""
    blocks = _load_blocks(row)
    if not blocks:
        return []
    grid = row.block_ms or LEGACY_BLOCK_MS
    factor = max(1, grid // BLOCK_MS)
    top = max(blocks)
    out: list[list[float] | None] = [None] * ((top + 1) * factor)
    for idx, pair in blocks.items():
        for j in range(factor):
            out[idx * factor + j] = pair
    return out


def live_waveform(db: Session, event_id: int, track_id: str) -> dict:
    """Stateless live read for /api/public/status: collected blocks plus the
    100 ms-normalized stereo values of the current (possibly still growing)
    recording."""
    row = get_recording(db, event_id, track_id)
    if row is None:
        return {"status": None, "blocks_collected": 0, "values": {}}
    values = recording_values(row)
    return {
        "status": row.status,
        "blocks_collected": len(values),
        "values": {str(i): v for i, v in enumerate(values) if v is not None},
    }


def recordings_map(db: Session, event_id: int, track_ids: list[str]) -> dict[str, list[list[float] | None]]:
    """Complete read path for mode "daemon": 100 ms-normalized stereo values
    (None-padded up to the highest recorded block, D-481) for every track with a
    finished (complete|partial) recording of the active event. D-487: rows marked
    "invalidated" are served too - the old wave stays visible until the song plays
    again and the live override replaces it."""
    out: dict[str, list[list[float] | None]] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
            TrackWaveformRecording.status.in_(["complete", "partial", "invalidated"]),
        )
    ).scalars().all()
    for row in rows:
        out[row.spotify_track_id] = recording_values(row)
    return out


def invalidate_all(db: Session, event_id: int, now: datetime | None = None) -> int:
    """D-495: mark every recording row of the event as "invalidated" (re-record on the
    next play); returns the number of rows flipped. Values stay stored and served."""
    now = now or _now()
    rows = db.execute(select(TrackWaveformRecording).where(TrackWaveformRecording.event_id == event_id)).scalars().all()
    n = 0
    for row in rows:
        if row.status != "invalidated":
            row.status = "invalidated"
            row.updated_at = to_iso(now)
            n += 1
    db.flush()
    return n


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
