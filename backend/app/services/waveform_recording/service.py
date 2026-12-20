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

from .blocks import *  # noqa: F401,F403
from .blocks import _stored_in_raster  # noqa: F401
from .blocks import _load_blocks  # noqa: F401
from .blocks import _save_blocks  # noqa: F401
from .blocks import _load_history  # noqa: F401
from .blocks import _save_history  # noqa: F401
from .blocks import _merge_history_measurement  # noqa: F401
from .blocks import _maybe_clear_history_if_complete  # noqa: F401
from .blocks import _ensure_block_grid  # noqa: F401
from .blocks import _normalize_sample  # noqa: F401
from .blocks import _percentile  # noqa: F401
from .revalidation import *  # noqa: F401,F403
from .revalidation import _tonality_changed  # noqa: F401
from .revalidation import _noise_affected_indices  # noqa: F401
from .revalidation import _has_noise_trigger  # noqa: F401
from .metrics import *  # noqa: F401,F403
from .metrics import _apply_metrics  # noqa: F401
from .flags import *  # noqa: F401,F403
from .flags import _load_flags  # noqa: F401
from .flags import _save_flags  # noqa: F401
from .flags import _merge_flag_measurement  # noqa: F401
from .lifecycle import *  # noqa: F401,F403
from .lifecycle import _now  # noqa: F401

