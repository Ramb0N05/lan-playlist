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

from .blocks import *  # sibling (split module)
from .blocks import _stored_in_raster  # sibling private name (split module)
from .blocks import _load_blocks  # sibling private name (split module)
from .blocks import _save_blocks  # sibling private name (split module)
from .blocks import _load_history  # sibling private name (split module)
from .blocks import _save_history  # sibling private name (split module)
from .blocks import _merge_history_measurement  # sibling private name (split module)
from .blocks import _maybe_clear_history_if_complete  # sibling private name (split module)
from .blocks import _ensure_block_grid  # sibling private name (split module)
from .blocks import _normalize_sample  # sibling private name (split module)
from .blocks import _percentile  # sibling private name (split module)
from .blocks import _now  # cross-ref (split fix)

FEATURE_FLAGS = ("zaag", "triplet_kick", "reverse_bass", "metal_wall")


def _known_flags() -> set:
    """PLG-ANF-013: accepted flag names - the FEATURE_FLAGS fallback (old daemons,
    PLG-ANF-010) plus the [ui].flag of every enabled plugin (installed + builtin),
    the same merged source as GET /api/features. Lazy import to avoid import cycles."""
    try:
        from ...plugins.public_routes import known_feature_flags

        return known_feature_flags()
    except Exception:
        logging.getLogger(__name__).exception("_known_flags: plugin source unavailable, core fallback only")
        return set(FEATURE_FLAGS)


def _load_flags(row: TrackWaveformRecording) -> dict[int, list[str]] | None:
    """D-570: parse row.feature_flags -> {block_idx: [flags]}. Returns None when the column
    is NULL - the altrow marker: the row has NO flag data (written by a daemon before this
    feature version) and behaves unchanged; a non-NULL value (incl. "{}") means flag data
    is present (possibly no flags set)."""
    if row.feature_flags is None:
        return None
    try:
        raw = json.loads(row.feature_flags)
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[int, list[str]] = {}
    for k, v in raw.items():
        try:
            idx = int(k)
        except (TypeError, ValueError):
            continue
        if isinstance(v, (list, tuple)):
            known = _known_flags()
            out[idx] = sorted({str(f) for f in v if str(f) in known})
        else:
            out[idx] = []
    return out


def _save_flags(row: TrackWaveformRecording, flags: dict[int, list[str]], now: datetime) -> None:
    row.feature_flags = json.dumps({str(k): sorted(set(flags[k])) for k in sorted(flags)}, separators=(",", ":"))
    row.updated_at = to_iso(now)


def majority_flags(measurements: list[list[str]]) -> list[str]:
    """D-570 + PLG-ANF-013: strict-majority merge of one block's flag measurements - a
    flag counts for the block when it was set in MORE than half of all measurements (per
    flag independent); a single measurement yields exactly its own flags. The flag set is
    the UNION of all flags present in the measurements (FEATURE_FLAGS stays as the
    fallback export for old daemons), so plugin flags like "microwave" merge too."""
    if not measurements:
        return []
    half = len(measurements) / 2.0
    union = {f for m in measurements for f in m}
    return sorted(f for f in union if sum(1 for m in measurements if f in m) > half)


def _merge_flag_measurement(row: TrackWaveformRecording, hist: dict, idx: int, flags: list[str], now: datetime) -> list[str]:
    """D-570: append one flag measurement of a block to the history (D-535 pattern,
    parallel to the block values) and return the strict-majority merged flag set."""
    vals = hist["flags"].setdefault(str(int(idx)), [])
    known = _known_flags()
    vals.append(sorted({str(f) for f in flags if str(f) in known}))
    merged = majority_flags(vals)
    _save_history(row, hist, now)
    return merged


def parse_feature_flags(flags) -> list[tuple[int, list[str]]]:
    """D-570: parse the heartbeat's feature_flags list [[idx, [flag, ...]], ...] - malformed
    entries dropped, unknown flag names dropped."""
    out: list[tuple[int, list[str]]] = []
    for entry in flags or []:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        try:
            idx = int(entry[0])
        except (TypeError, ValueError):
            continue
        vals = entry[1] if isinstance(entry[1], (list, tuple)) else [entry[1]]
        known = _known_flags()
        fl = sorted({str(f) for f in vals if str(f) in known})
        out.append((idx, fl))
    return out


def merge_feature_flags(db: Session, event_id: int, track_id: str, flags: list, now: datetime | None = None) -> int:
    """D-570: merge the heartbeat's (block_index, [flags]) pairs into the recording row
    (live path, initial/partial_refetch modes) - FIRST WRITE WINS per block index, exactly
    like merge_samples: a re-delivered batch never overwrites. The first write also flips
    the altrow marker (feature_flags NULL -> "{}" / data). Returns the highest handled
    block index (-1 for an empty list). Recomputes the metrics (D-571 energy integration)."""
    now = now or _now()
    parsed = parse_feature_flags(flags)
    if not parsed:
        return -1
    row = get_recording(db, event_id, track_id)
    if row is None:
        row = TrackWaveformRecording(
            event_id=event_id, spotify_track_id=track_id, seconds="{}", duration_ms=0,
            status="growing", block_ms=BLOCK_MS, created_at=to_iso(now), updated_at=to_iso(now),
        )
        db.add(row)
    stored = _load_flags(row)
    if stored is None:
        stored = {}
        row.feature_flags = "{}"  # D-570: marker flips from "no flag data" to "flag data present"
    ack = -1
    changed = False
    for idx, fl in parsed:
        ack = max(ack, idx)
        if idx not in stored:  # first write wins (dedup of re-delivered batches)
            stored[idx] = fl
            changed = True
    if changed:
        _save_flags(row, stored, now)
    blocks = _load_blocks(row)
    from .metrics import _apply_metrics  # lazy (avoids import cycle)
    _apply_metrics(row, blocks, now)  # D-549/D-571: full recompute incl. the flag adjustment
    db.flush()
    return ack


def recordings_flags(db: Session, event_id: int, track_ids: list[str]) -> dict[str, dict[str, list[str]] | None]:
    """D-570: {str(block_idx): [flags]} per finished (complete|partial|invalidated) recording
    of the active event; None per track when the row has NO flag data (altrow marker NULL -
    the row behaves unchanged and is never feature-adjusted). Served by the waveforms endpoint."""
    out: dict[str, dict[str, list[str]] | None] = {}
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
        flags = _load_flags(row)
        out[row.spotify_track_id] = {str(k): v for k, v in flags.items()} if flags is not None else None
    return out

