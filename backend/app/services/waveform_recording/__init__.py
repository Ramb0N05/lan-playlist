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
from .revalidation import *  # noqa: F401,F403
from .metrics import *  # noqa: F401,F403
from .flags import *  # noqa: F401,F403
from .lifecycle import *  # noqa: F401,F403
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
from .revalidation import _tonality_changed  # noqa: F401
from .revalidation import _noise_affected_indices  # noqa: F401
from .revalidation import _has_noise_trigger  # noqa: F401
from .metrics import _apply_metrics  # noqa: F401
from .flags import _load_flags  # noqa: F401
from .flags import _save_flags  # noqa: F401
from .flags import _merge_flag_measurement  # noqa: F401
from .lifecycle import _now  # noqa: F401
from .service import *  # noqa: F401,F403


# --- split-module compat: forward attribute writes to the owning submodule (and to any
# sibling submodule sharing a header-imported name, e.g. get_settings) so monkeypatch
# on the package keeps working exactly as with the former single module (MOD-B1..B4) ---
import sys as _sys
from types import ModuleType as _MT


class _SplitPackage(_MT):
    def __setattr__(self, name, value):
        mod = _OWNERS.get(name)
        targets = []
        if mod is not None:
            targets.append(_sys.modules.get(__name__ + "." + mod))
        for _m in _SUBMODULES:
            _full = _sys.modules.get(__name__ + "." + _m)
            if _full is not None and name in vars(_full):
                targets.append(_full)
        for _t in targets:
            if _t is not None:
                object.__setattr__(_t, name, value)
        super().__setattr__(name, value)


_SUBMODULES = ['blocks', 'flags', 'lifecycle', 'metrics', 'revalidation', 'service']
_OWNERS = {'logger': 'blocks', 'BLOCK_MS': 'blocks', 'LEGACY_BLOCK_MS': 'blocks', 'SILENCE_FLOOR': 'blocks', 'SILENCE_SHARE': 'blocks', 'expected_block_count': 'blocks', '_stored_in_raster': 'blocks', 'coverage_of': 'blocks', 'is_complete': 'blocks', '_load_blocks': 'blocks', '_save_blocks': 'blocks', '_load_history': 'blocks', '_save_history': 'blocks', 'clear_history': 'blocks', '_merge_history_measurement': 'blocks', '_maybe_clear_history_if_complete': 'blocks', '_ensure_block_grid': 'blocks', '_normalize_sample': 'blocks', 'merge_samples': 'blocks', 'missing_blocks': 'blocks', 'block_indices': 'blocks', 'parse_samples': 'blocks', 'block_level': 'blocks', '_percentile': 'blocks', 'recording_values': 'blocks', 'live_waveform': 'blocks', 'NOISE_DYN_RANGE': 'revalidation', 'NOISE_MEAN_LEVEL': 'revalidation', 'SHORT_SONG_MS': 'revalidation', 'SHORT_SONG_COVERAGE_GATE': 'revalidation', 'COVERAGE_GATE': 'revalidation', 'min_coverage_gate': 'revalidation', 'INTRO_WINDOW_BLOCKS': 'revalidation', 'REVALIDATION_BPM_CLEAR_MAX_DIFF': 'revalidation', 'FULL_REVALIDATION_NOISE_ABS_DIFF': 'revalidation', 'NOISE_TRIGGER_CONSECUTIVE_BLOCKS': 'revalidation', 'NOISE_PENDING_CAP': 'revalidation', 'is_silent_or_noise': 'revalidation', 'recording_mode': 'revalidation', 'needs_recording': 'revalidation', 'bump_recording_plays': 'revalidation', '_tonality_changed': 'revalidation', '_noise_affected_indices': 'revalidation', '_has_noise_trigger': 'revalidation', 'apply_revalidation': 'revalidation', 'discard_blocks': 'revalidation', 'reset_recording_for_rerecord': 'revalidation', 'invalidate_all': 'revalidation', 'delete_event_recordings': 'revalidation', 'TEKK_MIN_BPM': 'metrics', 'TEKK_MIN_PULSE': 'metrics', 'PULSE_MIN_BLOCKS': 'metrics', 'ENERGY_LOUD_WEIGHT': 'metrics', 'ENERGY_DYN_WEIGHT': 'metrics', 'ENERGY_SIL_WEIGHT': 'metrics', 'DYNAMICS_DIVISOR_DB': 'metrics', 'LOUD_FULL_SCALE_DBFS': 'metrics', 'ENERGY_FEATURE_MAX_ADJUST': 'metrics', 'ENERGY_METAL_MAX_ADJUST': 'metrics', 'ENERGY_METAL_CAP': 'metrics', 'pulse_score': 'metrics', 'compute_track_metrics': 'metrics', '_apply_metrics': 'metrics', 'mirror_metrics_to_cache': 'metrics', 'recordings_bpm': 'metrics', 'recordings_energies': 'metrics', 'set_analysis': 'metrics', 'apply_final_analysis': 'metrics', 'recording_key': 'metrics', 'recordings_keys': 'metrics', 'recordings_complete': 'metrics', 'recordings_invalidated': 'metrics', 'recordings_map': 'metrics', 'diagnose_recordings': 'metrics', 'FEATURE_FLAGS': 'flags', '_load_flags': 'flags', '_save_flags': 'flags', 'majority_flags': 'flags', '_merge_flag_measurement': 'flags', 'parse_feature_flags': 'flags', 'merge_feature_flags': 'flags', 'recordings_flags': 'flags', '_now': 'lifecycle', 'get_recording': 'lifecycle', 'finalize_recording': 'lifecycle'}
_sys.modules[__name__].__class__ = _SplitPackage
