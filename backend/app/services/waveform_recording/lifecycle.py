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
from .blocks import get_recording, _now  # cross-ref (split fix)
from .metrics import _apply_metrics  # cross-ref (split fix)
from .metrics import mirror_metrics_to_cache  # cross-ref (split fix)

def _now() -> datetime:
    return datetime.now(timezone.utc)



def finalize_recording(db: Session, event_id: int, track_id: str, duration_ms: int | None = None, now: datetime | None = None) -> str | None:
    """D-534 (aendert D-484): finalize a growing recording on track change/stop:
    "complete" only when EVERY expected raster index 0..ceil(duration_ms/block_ms)-1
    is stored (coverage == 1.0 - a recording started mid-song is NOT complete even
    when its block count would cover the duration); blocks above the raster are
    irrelevant. Otherwise "partial". Returns the final status (None when no row)."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return None
    if duration_ms:
        row.duration_ms = int(duration_ms)
    blocks = _load_blocks(row)
    row.status = "complete" if is_complete(row) else "partial"
    if row.status == "complete":
        clear_history(row, now)  # D-535: history dropped once the row is complete
    _apply_metrics(row, blocks, now)  # D-549: full recompute from the raw blocks at finalize
    mirror_metrics_to_cache(db, event_id, track_id, now)  # D-549: mirror + history median (dropped at complete)
    # D-519: bpm is daemon-reported (set_analysis), not estimated here anymore
    row.updated_at = to_iso(now)
    db.flush()
    return row.status

