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

# D-497 (A3 thresholds, RMS scale 0..1): measurable criteria for a play that is
# "mostly silence or noise" - all samples of such a play are discarded
SILENCE_FLOOR = 0.02  # block level (mean of l, r) below this counts as silent
SILENCE_SHARE = 0.90  # share of silent blocks at/above which a play is "mostly silent"
# D-522 (aendert D-497 A3): the noise clause must not catch mastered songs - a loud,
# heavily compressed master still shows a small but nonzero 100 ms RMS dynamic range
# (p90 - p10 in the 0.01..0.03 band), so only an essentially FLAT loud signal
# (p90 - p10 <= 0.01) counts as noise now; the former 0.03 threshold discarded the
# complete play of most mastered songs and the wave never completed
NOISE_DYN_RANGE = 0.01  # p90 - p10 of block levels at/below which a play is flat
NOISE_MEAN_LEVEL = 0.03  # ...and the mean level at/above which flat = noise
# D-497: a revalidation block deviating more than this (absolute, per channel, 0..1)
# from the stored value marks the revalidation as pending
BLOCK_DEVIATION_THRESHOLD = 0.25

# D-519 (aendert D-499/D-505/D-511): BPM and tonality are NO LONGER estimated in the
# backend from the RMS blocks - the daemon evaluates them from the PCM (numpy, chroma
# vs Krumhansl-Schmuckler profiles + onset-autocorrelation BPM, daemon/analysis.py)
# and transports only the evaluated values (track_key/track_mode/bpm) in the
# heartbeat; they are stored on the recording row (set_analysis) and served from there.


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
    # D-519: bpm is daemon-reported (set_analysis), not estimated here anymore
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


def block_indices(row: TrackWaveformRecording | None) -> set[int]:
    """D-497: the block indices currently stored on a row (empty set for no row)."""
    return set(_load_blocks(row).keys()) if row is not None else set()


def parse_samples(samples: list) -> list[tuple[int, list[float]]]:
    """D-497: public wrapper around _normalize_sample - the (block_index, [l, r])
    pairs of one heartbeat batch, malformed entries dropped."""
    return [p for p in (_normalize_sample(s) for s in samples or []) if p is not None]


def block_level(pair: list[float]) -> float:
    """D-497: mono level of one stereo block (mean of both channels), 0..1."""
    return (float(pair[0]) + float(pair[1])) / 2.0


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def is_silent_or_noise(levels: list[float]) -> bool:
    """D-497 (A3 criteria, aendert D-522): a play whose block levels are mostly below
    SILENCE_FLOOR (share >= SILENCE_SHARE) is 'mostly silent'; a play whose dynamic
    range (p90 - p10) is <= NOISE_DYN_RANGE (0.01 - essentially flat) while its mean
    level is >= NOISE_MEAN_LEVEL is flat noise. Mastered songs with a small but real
    dynamic range (p90 - p10 > 0.01) are NOT noise; a quiet sung passage (low mean but
    real dynamic range, or mean below the noise floor) is NOT classified either."""
    vals = sorted(float(v) for v in levels if v is not None)
    if not vals:
        return True  # no audio at all -> discard
    silent = sum(1 for v in vals if v < SILENCE_FLOOR)
    if silent / len(vals) >= SILENCE_SHARE:
        return True
    p90 = _percentile(vals, 0.9)
    p10 = _percentile(vals, 0.1)
    mean = sum(vals) / len(vals)
    if (p90 - p10) <= NOISE_DYN_RANGE and mean >= NOISE_MEAN_LEVEL:
        return True
    return False


def recording_mode(row: TrackWaveformRecording | None) -> str | None:
    """D-497: recording mode for the next play of a track (None = frozen, no record
    request). Decision tree: no row / invalidated -> initial; revalidation_pending
    -> full_revalidation (stays at this stage until confirmed); complete -> done;
    recording_plays 0 -> initial, 1 -> full_revalidation, 2 -> partial_refetch,
    >= 3 without pending -> frozen."""
    if row is None or row.status == "invalidated":
        return "initial"
    if row.revalidation_pending:
        return "full_revalidation"
    if row.status == "complete":
        return None  # D-472 stays: a complete waveform is never re-recorded
    plays = row.recording_plays or 0
    if plays <= 0:
        return "initial"
    if plays == 1:
        return "full_revalidation"
    if plays == 2:
        return "partial_refetch"
    return None  # frozen


def needs_recording(db: Session, event_id: int, track_id: str) -> bool:
    """The backend asks the daemon to (continue) recording unless the mode tree of
    D-497 says otherwise: no row / growing / partial / invalidated -> record,
    complete or frozen (>= 3 finished plays without pending revalidation) -> not."""
    return recording_mode(get_recording(db, event_id, track_id)) is not None


def bump_recording_plays(db: Session, event_id: int, track_id: str, now: datetime | None = None) -> int:
    """D-497: one finished recording play counted; returns the new counter value."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return 0
    row.recording_plays = (row.recording_plays or 0) + 1
    row.updated_at = to_iso(now)
    db.flush()
    return row.recording_plays


def apply_revalidation(db: Session, event_id: int, track_id: str, samples: list, now: datetime | None = None) -> bool:
    """D-497 full_revalidation: compare every delivered block against the stored
    value - a per-channel deviation > BLOCK_DEVIATION_THRESHOLD marks the
    revalidation pending, smaller deviations correct the stored value; blocks that
    are still missing after the play also mark it pending. Returns the pending
    flag and persists it on the row."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return False
    blocks = _ensure_block_grid(row)
    pending = False
    for idx, pair in parse_samples(samples):
        if idx in blocks:
            dev = max(abs(pair[0] - blocks[idx][0]), abs(pair[1] - blocks[idx][1]))
            if dev > BLOCK_DEVIATION_THRESHOLD:
                pending = True
            else:
                blocks[idx] = pair  # small deviation -> correct the stored value
        else:
            blocks[idx] = pair
    grid = row.block_ms or BLOCK_MS
    expected = -(-row.duration_ms // grid) if row.duration_ms > 0 else 0  # ceil
    if expected and len(blocks) < expected:
        pending = True  # blocks still missing after the play
    row.revalidation_pending = 1 if pending else 0
    _save_blocks(row, blocks, now)
    db.flush()
    return pending


def discard_blocks(db: Session, event_id: int, track_id: str, indices, now: datetime | None = None) -> int:
    """D-497: drop the given block indices from the stored row (a silent/noise play
    delivered them, they are discarded - previously stored values stay). Returns
    the number of blocks actually removed."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return 0
    blocks = _load_blocks(row)
    drop = set()
    for i in indices or []:
        try:
            drop.add(int(i))
        except (TypeError, ValueError):
            continue
    n = 0
    for i in drop:
        if i in blocks:
            del blocks[i]
            n += 1
    if n:
        _save_blocks(row, blocks, now)
        db.flush()
    return n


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
        return {"status": None, "blocks_collected": 0, "values": {}, "bpm": None}
    values = recording_values(row)
    return {
        "status": row.status,
        "blocks_collected": len(values),
        "values": {str(i): v for i, v in enumerate(values) if v is not None},
        # D-499/D-519: live BPM - the daemon-reported value of the recording (None until estimable)
        "bpm": row.bpm,
    }


def recordings_bpm(db: Session, event_id: int, track_ids: list[str]) -> dict[str, float | None]:
    """D-499/D-519: BPM per finished (complete|partial|invalidated) recording of the
    active event - the daemon-reported value stored on the row (None until estimable)."""
    out: dict[str, float | None] = {}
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
        out[row.spotify_track_id] = row.bpm
    return out


def set_analysis(db: Session, event_id: int, track_id: str, key=None, mode=None, bpm=None, now: datetime | None = None) -> None:
    """D-519: store the daemon-reported evaluated values (track_key 0..11, track_mode
    0/1, bpm) on the recording row - the latest reported value wins. Creates the row
    when it does not exist yet (same upsert pattern as merge_samples)."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        row = TrackWaveformRecording(
            event_id=event_id, spotify_track_id=track_id, seconds="{}", duration_ms=0,
            status="growing", block_ms=BLOCK_MS, created_at=to_iso(now), updated_at=to_iso(now),
        )
        db.add(row)
    if key is not None:
        try:
            k = int(key)
            if 0 <= k <= 11:
                row.track_key = k  # out-of-range values are ignored, the last valid one stays
        except (TypeError, ValueError):
            pass
    if mode is not None:
        try:
            m = int(mode)
            if m in (0, 1):
                row.track_mode = m
        except (TypeError, ValueError):
            pass
    if bpm is not None:
        try:
            row.bpm = float(bpm)
        except (TypeError, ValueError):
            pass
    row.updated_at = to_iso(now)
    db.flush()


def recording_key(db: Session, event_id: int, track_id: str) -> dict | None:
    """D-519: the daemon-reported {key, mode} of one recording row (None until estimable)."""
    row = get_recording(db, event_id, track_id)
    if row is None or row.track_key is None or row.track_mode not in (0, 1):
        return None
    return {"key": int(row.track_key), "mode": int(row.track_mode)}


def recordings_keys(db: Session, event_id: int, track_ids: list[str]) -> dict[str, dict | None]:
    """D-519: {key, mode} per daemon recording of the active event (daemon mode keys
    map of /api/public/waveforms - values reported by the daemon, None until estimable)."""
    out: dict[str, dict | None] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
        )
    ).scalars().all()
    for row in rows:
        if row.track_key is not None and row.track_mode in (0, 1):
            out[row.spotify_track_id] = {"key": int(row.track_key), "mode": int(row.track_mode)}
        else:
            out[row.spotify_track_id] = None
    return out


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


def reset_recording_for_rerecord(db: Session, event_id: int, track_id: str, now: datetime | None = None) -> bool:
    """D-522 (aendert D-487, D-531): a new recording of an invalidated song has STARTED -
    drop the old stored wave immediately (not only on the first delivered sample), so
    the old values stop being served by recordings_map/live_waveform from the next status
    read on. The reset also clears recording_plays and revalidation_pending, so
    recording_mode is "initial" again right after the reset - a frozen row (plays >= 3)
    would otherwise stay frozen and the record request would never go out. The
    daemon-reported analysis values track_key/track_mode/bpm belong to the OLD wave and
    are cleared as well; the new estimate arrives via the daemon heartbeats
    (set_analysis, D-519/D-524). Returns True when a row was reset."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None or row.status != "invalidated":
        return False
    row.seconds = "{}"
    row.block_ms = BLOCK_MS
    row.status = "growing"
    row.recording_plays = 0
    row.revalidation_pending = 0
    row.track_key = None
    row.track_mode = None
    row.bpm = None
    row.updated_at = to_iso(now)
    db.flush()
    return True


def diagnose_recordings(db: Session, event_id: int) -> list[dict]:
    """D-527: read-only diagnostic of every recording row of the event - status,
    recording_plays, stored vs expected block count and the missing block intervals
    (inclusive [start, end]) over the expected 100 ms grid of the row's duration."""
    rows = db.execute(select(TrackWaveformRecording).where(TrackWaveformRecording.event_id == event_id)).scalars().all()
    out: list[dict] = []
    for row in rows:
        blocks = _load_blocks(row)
        grid = row.block_ms or BLOCK_MS
        expected = -(-row.duration_ms // grid) if row.duration_ms > 0 else 0  # ceil
        have = set(blocks)
        intervals: list[list[int]] = []
        i = 0
        while i < expected:
            if i not in have:
                j = i
                while j < expected and j not in have:
                    j += 1
                intervals.append([i, j - 1])
                i = j
            else:
                i += 1
        out.append({
            "spotify_track_id": row.spotify_track_id,
            "status": row.status,
            "recording_plays": row.recording_plays or 0,
            "duration_ms": row.duration_ms,
            "blocks_stored": len(blocks),
            "blocks_expected": expected,
            "missing_intervals": intervals,
        })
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
