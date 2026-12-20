"""D-472/D-484: storage and merge logic for daemon-recorded waveforms (mode "daemon").

The daemon captures one per-channel RMS pair [l, r] per BLOCK_MS = 100 ms block of
the loopback stream (D-484) and transports (since the last waveform_ack) pairs
(block_index, [l, r]) inside the heartbeat. Block indices are mapped via
progress_ms on the daemon, so seeks land in the right block. Merge rules:
double-sends deduplicate (same block_index keeps its first value - a seek backwards
never overwrites existing values), the row is event-scoped (PK event_id +
spotify_track_id) and finalized on track change/stop to "complete" only when every
expected raster index 0..ceil(duration_ms/block_ms)-1 is stored (D-534: 100%
coverage, not a block count), else "partial".

Legacy rows (D-484 migration: block_ms = 1000, one mono float per second) are
upsampled on read - every value is repeated 10x and upmixed to [v, v] - so all
read paths (live_waveform, recordings_map) always deliver 100 ms stereo data.
"""

from __future__ import annotations

import json
import logging
import statistics
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import TrackWaveformRecording
from ...timeutil import to_iso

INTRO_WINDOW_BLOCKS = 50  # first 5 s at 100 ms blocks (moved here as shared constant)

def get_recording(db: Session, event_id: int, track_id: str) -> TrackWaveformRecording | None:
    return db.get(TrackWaveformRecording, (event_id, track_id))



def _now():
    return datetime.now(timezone.utc)


logger = logging.getLogger(__name__)


BLOCK_MS = 100  # D-484: capture/grid block size in ms (legacy rows: 1000)


LEGACY_BLOCK_MS = 1000


SILENCE_FLOOR = 0.02  # block level (mean of l, r) below this counts as silent


SILENCE_SHARE = 0.90  # share of silent blocks at/above which a play is "mostly silent"


def expected_block_count(duration_ms: int | None, block_ms: int = BLOCK_MS) -> int:
    """D-534: number of block indices the raster expects - ceil(duration_ms/block_ms),
    indices 0..expected-1. duration_ms <= 0 means no expectation (never complete)."""
    if duration_ms is None or int(duration_ms) <= 0:
        return 0
    grid = int(block_ms) if block_ms and int(block_ms) > 0 else BLOCK_MS
    return -(-int(duration_ms) // grid)  # ceil


def _stored_in_raster(row: TrackWaveformRecording, blocks: dict[int, list[float]] | None = None) -> int:
    """D-534: stored block indices inside the expected raster [0, expected)."""
    grid = row.block_ms or BLOCK_MS
    expected = expected_block_count(row.duration_ms, grid)
    if expected <= 0:
        return 0
    have = _load_blocks(row) if blocks is None else blocks
    return sum(1 for i in have if 0 <= i < expected)


def coverage_of(row: TrackWaveformRecording | None, blocks: dict[int, list[float]] | None = None) -> float:
    """D-534: share of the expected raster actually stored (0..1); 1.0 = complete.
    D-560/D-563: pass the in-memory blocks to rate a not-yet-saved bestand."""
    if row is None:
        return 0.0
    grid = row.block_ms or BLOCK_MS
    expected = expected_block_count(row.duration_ms, grid)
    if expected <= 0:
        return 0.0
    return _stored_in_raster(row, blocks) / expected


def is_complete(row: TrackWaveformRecording | None) -> bool:
    """D-534: complete exactly at 100% raster coverage (duration known and every
    expected index present); blocks above the raster are irrelevant."""
    return row is not None and coverage_of(row) >= 1.0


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


def _load_history(row: TrackWaveformRecording) -> dict:
    """D-535 (aendert D-570): measurement history {"blocks": {"<idx>": [[l, r], ...]},
    "bpm": [..], "flags": {"<idx>": [[flag, ...], ...]}} - the flag measurements run parallel
    to the block-value measurements (D-570 majority merge)."""
    try:
        raw = json.loads(row.analysis_history or "{}")
    except Exception:
        return {"blocks": {}, "bpm": [], "flags": {}}
    if not isinstance(raw, dict):
        return {"blocks": {}, "bpm": [], "flags": {}}
    blocks = raw.get("blocks") if isinstance(raw.get("blocks"), dict) else {}
    bpm = raw.get("bpm") if isinstance(raw.get("bpm"), list) else []
    flags = raw.get("flags") if isinstance(raw.get("flags"), dict) else {}
    return {
        "blocks": {str(k): v for k, v in blocks.items()},
        "bpm": [float(v) for v in bpm],
        "flags": {str(k): v for k, v in flags.items()},
    }


def _save_history(row: TrackWaveformRecording, hist: dict, now: datetime) -> None:
    row.analysis_history = json.dumps(hist, separators=(",", ":"))
    row.updated_at = to_iso(now)


def clear_history(row: TrackWaveformRecording, now: datetime) -> None:
    """D-535: drop the measurement history (row complete, rerecord reset, discard)."""
    if row.analysis_history and row.analysis_history != "{}":
        row.analysis_history = "{}"
        row.updated_at = to_iso(now)


def _merge_history_measurement(row: TrackWaveformRecording, hist: dict, kind: str, value, now: datetime):
    """D-535: append one measurement to the history and return the merged value -
    2 measurements -> mean of old+new, 3 or more -> median over all measurements."""
    if kind == "bpm":
        vals = hist["bpm"]
        vals.append(float(value))
        merged = sum(vals) / len(vals) if len(vals) == 2 else float(statistics.median(vals))
    else:
        idx = str(int(kind))
        vals = hist["blocks"].setdefault(idx, [])
        pair = [float(value[0]), float(value[1])]
        vals.append(pair)
        if len(vals) == 2:
            merged = [(vals[0][0] + vals[1][0]) / 2.0, (vals[0][1] + vals[1][1]) / 2.0]
        else:
            merged = [float(statistics.median(v[c] for v in vals)) for c in (0, 1)]
    _save_history(row, hist, now)
    return merged


def _maybe_clear_history_if_complete(row: TrackWaveformRecording, blocks: dict[int, list[float]], now: datetime) -> None:
    """D-535: the history is dropped as soon as the row reaches coverage 1.0."""
    grid = row.block_ms or BLOCK_MS
    expected = expected_block_count(row.duration_ms, grid)
    if expected > 0 and _stored_in_raster(row, blocks) >= expected:
        clear_history(row, now)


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
    from .metrics import _apply_metrics  # lazy (avoids import cycle)
    _apply_metrics(row, blocks, now)  # D-549: live full recompute from the raw blocks after every merge
    _maybe_clear_history_if_complete(row, blocks, now)  # D-535: history dropped at coverage 1.0
    db.flush()
    return ack


def missing_blocks(db: Session, event_id: int, track_id: str, current_block: int | None = None, window_blocks: int | None = None) -> list[int]:
    """D-594 (aendert D-493/D-546): ALL missing raster indices of the row, ascending -
    every index in [0, expected) that is not stored yet, no capture window and no lead
    cap (the D-493 window [current_block, current_block+100] and the D-546
    MISSING_BLOCKS_LEAD_CAP are gone). Payload: 2 floats per missing block (~3600
    floats at 1800 blocks for a full 3-minute song). The legacy parameters
    current_block/window_blocks are accepted but ignored (downward compatible call
    sites). The list refreshes with every heartbeat response."""
    row = get_recording(db, event_id, track_id)
    have = set(_load_blocks(row)) if row is not None else set()
    grid = row.block_ms if row is not None and row.block_ms else BLOCK_MS
    expected = expected_block_count(row.duration_ms if row is not None else 0, grid)
    if expected <= 0:
        return []
    return [i for i in range(expected) if i not in have]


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
    recording. D-570: "flags" carries the per-block feature flags ({str(idx): [flags]}),
    None when the row has no flag data (altrow marker)."""
    row = get_recording(db, event_id, track_id)
    if row is None:
        return {"status": None, "blocks_collected": 0, "values": {}, "bpm": None, "energy": None, "flags": None}
    values = recording_values(row)
    from .flags import _load_flags  # lazy (avoids import cycle)
    flags = _load_flags(row)
    return {
        "status": row.status,
        "blocks_collected": len(values),
        "values": {str(i): v for i, v in enumerate(values) if v is not None},
        # D-499/D-519: live BPM - the daemon-reported value of the recording (None until estimable)
        "bpm": row.bpm,
        "energy": row.energy_score,  # D-549: live energy score of the recording (None without data)
        "flags": {str(k): v for k, v in flags.items()} if flags is not None else None,  # D-570
    }

