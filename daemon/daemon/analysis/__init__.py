"""D-524 (aendert D-519): evaluated audio analysis of the loopback PCM - key and BPM,
now computed with librosa (ISC license, the only new daemon dependency).

Privacy: only the evaluated values ever leave the daemon - track_key (0..11, C = 0,
Spotify convention), track_mode (1 = major, 0 = minor) and bpm (float). The heartbeat
transports exactly these fields; PCM or spectral data is never transported or stored.

Key detection: per captured 100 ms block a 12-dim chroma vector (librosa.feature.chroma_stft,
n_fft=4096, hop 512) is accumulated as a SUM over the whole song (constant 12 floats) plus a
rolling window of the last WINDOW_SEC blocks for the live estimate. The chroma vector is
correlated (Pearson) against a fixed 2:1 weighted ensemble of the published Krumhansl-Schmuckler
and Temperley-Kostka-Payne key profiles (12 major + 12 minor rotations each - D-528c: measured
on the 24-tonality corpus and the four reference songs, see KEY_PROFILE_SETS); the best
weighted score wins.

BPM: the onset-strength envelope (librosa.onset.onset_strength, positive spectral flux, hop
512 ~ 11.6 ms) is computed CONTINUOUSLY across the 100 ms block boundaries via a fixed-size PCM
ring (D-528a: per-block isolated onsets lose the flux frame at every block boundary and alias
against the block grid; measured: the ring envelope removes both). Tempo = librosa.beat.beat_track
(dynamic programming) on that envelope, then the metrical level (b, 2b, b/2, 3b/2, 2b/3)
is resolved by autocorrelation strength over the whole 60..240 BPM range (D-564, aendert D-528:
uptempo/frenchcore reach 200-230+) - the fundamental period is the highest-BPM candidate whose
autocorrelation reaches FUNDAMENTAL_STRENGTH_SHARE (0.7 since D-564, was 90% in D-528b) of the
strongest candidate (Ellis-style; selection by strength, not by proximity to 120 BPM).

Incremental accumulation (D-524): no song-length PCM is kept - only a FIXED RING_SEC PCM ring
(constant memory, D-568: 10 s ~ 3.5 MB float64 mono at 44.1 kHz) plus per block the chroma
vector and the newly emitted onset frames, so the analysis memory is independent of the song
length in PCM terms. The per-block onset cost stays O(block), not proportional to RING_SEC
(D-568: incremental frame computation from a small context tail). The capture read stays the
only audio source (no second stream is opened). Live estimates refresh every ANALYSIS_INTERVAL_SEC
of audio from the rolling window; at a track change/stop the FINAL values are recomputed from the
full-song accumulation (SongAccumulator.final_estimate) and transported with the beat that
observes the change, before the accumulation is reset.

D-582 (validation + fine-tuning on GiantSteps+ / GTZAN / Extended Ballroom, see
calibration_report.md and daemon/tools/calibrate_datasets.py - all audio in-memory only):
the key side was re-confirmed optimal (2:1 Krumhansl/Temperley Pearson beats every other
weighting/similarity/transform and CQT chroma on the combined corpus - no change). BPM: the
candidate set in estimate_bpm_onset is EXPANDED (never shrunk, D-564 constraint) with the
local maxima of the full-range 60..240 autocorrelation grid (0.5 BPM steps); selection stays
"highest-BPM candidate with ac >= FUNDAMENTAL_STRENGTH_SHARE * max" (share 0.7 unchanged -
raising it breaks the D-564 220 BPM click case, lowering it or argmax selection regresses
GiantSteps+). Ablations and per-corpus metrics: calibration_report.md.

D-581 (calibration on the 16-song real corpus, feature_manifest.json + daemon/tools): the
published parameter set was re-measured and CONFIRMED optimal, no value changed. Key: profile
weightings 1:1 / 3:1 / 1:2 / Krumhansl-alone / Temperley-alone and a global major/minor prior
(0.5..3.0) were swept against the corpus - all score <= the current 2:1 ensemble (8/16 exact
keys + 24/24 synthetic 24-tonality corpus); the 8 misses are stable parallel-mode/dominant
confusions under EVERY generic variant, so they are pinned as documented deviations in
test_analysis.py (CALIBRATION_KEY_DEVIATIONS pattern), never song-specific rules. BPM:
FUNDAMENTAL_STRENGTH_SHARE 0.7 re-confirmed - bpm_tendency "fitting" lands within +-2 of
spotify_bpm for 12/13 songs (Numb is a documented +3.5 deviation, stable 157.5-158 across all
windows), "faster" resolves to the double-time candidate where it is in range (LIZARD 92->185,
Master Of Puppets 105->209, BFG 152->232); where 2b exceeds BPM_MAX (MICROWAVE 150->300,
Drilla Killa 160->320) the fundamental b is reported (documented range limitation, not a rule
change). The 10 s ring window and the full-song estimate agree on the majority BPM and key of
every corpus song - no window-logic change.
"""

from __future__ import annotations

import math
import threading
from collections import deque

import librosa
import numpy as np

from .primitives import *  # noqa: F401,F403
from .key_bpm import *  # noqa: F401,F403
from .api import *  # noqa: F401,F403
from .accumulator import *  # noqa: F401,F403
from .primitives import _mono  # noqa: F401
from .primitives import _pearson  # noqa: F401
from .primitives import _autocorr  # noqa: F401
from .primitives import _interp_ac  # noqa: F401
from .primitives import _rms_ok  # noqa: F401
from .primitives import _spectral_flatness  # noqa: F401
from .primitives import _consec_corr  # noqa: F401
from .primitives import _env_autocorr_at  # noqa: F401
from .primitives import _xcorr_at  # noqa: F401
from .api import _majority_flags  # noqa: F401


# --- split-module compat: forward attribute writes to the owning submodule (and any
# sibling sharing a header-imported name) so monkeypatch on the package behaves like on
# the former single module (MOD-D1..D4) ---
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


_SUBMODULES = ['accumulator', 'api', 'key_bpm', 'primitives']
_OWNERS = {'WINDOW_SEC': 'primitives', 'MIN_ANALYSIS_SEC': 'primitives', 'ANALYSIS_INTERVAL_SEC': 'primitives', 'SILENCE_RMS': 'primitives', 'HOP_LENGTH': 'primitives', 'N_FFT': 'primitives', 'CHROMA_BINS': 'primitives', 'RING_SEC': 'primitives', 'FUNDAMENTAL_STRENGTH_SHARE': 'primitives', 'GRID_PEAK_SHARE': 'primitives', '_mono': 'primitives', 'CHROMA_SILENCE_RMS': 'primitives', 'chroma_block': 'primitives', 'onset_block': 'primitives', '_pearson': 'primitives', '_autocorr': 'primitives', '_interp_ac': 'primitives', '_rms_ok': 'primitives', '_spectral_flatness': 'primitives', '_consec_corr': 'primitives', '_env_autocorr_at': 'primitives', '_xcorr_at': 'primitives', 'KRUMHANSL_MAJOR': 'key_bpm', 'KRUMHANSL_MINOR': 'key_bpm', 'TEMPERLEY_MAJOR': 'key_bpm', 'TEMPERLEY_MINOR': 'key_bpm', 'KEY_PROFILE_SETS': 'key_bpm', 'BPM_MIN': 'key_bpm', 'BPM_MAX': 'key_bpm', 'estimate_key': 'key_bpm', 'estimate_bpm_onset': 'key_bpm', 'FEATURE_FLAG_ZAAG': 'api', 'FEATURE_FLAG_TRIPLET_KICK': 'api', 'FEATURE_FLAG_REVERSE_BASS': 'api', 'FEATURE_FLAG_METAL_WALL': 'api', 'FEATURE_FLAGS': 'api', 'FEATURE_STRIDE_BLOCKS': 'api', 'FEATURE_MIN_WINDOW_SEC': 'api', 'ZAAG_BAND_HZ': 'api', 'BASS_BAND_HZ': 'api', 'WALL_BAND_HZ': 'api', 'ZAAG_FLATNESS_MIN': 'api', 'ZAAG_STATIONARITY_MIN': 'api', 'ZAAG_AM_LOCK_MIN': 'api', 'ZAAG_AM_FAST_MIN': 'api', 'ZAAG_PULSE_MIN': 'api', 'ZAAG_SUSTAIN_MIN': 'api', 'ZAAG_FM_WOBBLE_MIN': 'api', 'ZAAG_MICROWAVE_SUSTAIN_MIN': 'api', 'ZAAG_MICROWAVE_STAT_MIN': 'api', 'ZAAG_MICROWAVE_PEAK_MIN': 'api', 'TRIPLET_BPM_MIN': 'api', 'TRIPLET_BPM_MAX': 'api', 'TRIPLET_AC_MIN': 'api', 'TRIPLET_AC3_MIN': 'api', 'TRIPLET_HALF_MAX': 'api', 'REVERSE_BASS_BDIFF_MIN': 'api', 'REVERSE_BASS_X0_MAX': 'api', 'REVERSE_BASS_XDISP_MIN': 'api', 'REVERSE_BASS_ZDISP_MIN': 'api', 'REVERSE_BASS_SHARE_MIN': 'api', 'REVERSE_BASS_BPM_MIN': 'api', 'REVERSE_BASS_BPM_MAX': 'api', 'REVERSE_BASS_PULSE_MIN': 'api', 'WALL_ENERGY_SHARE_MIN': 'api', 'WALL_FLATNESS_MIN': 'api', 'WALL_PULSE_MIN': 'api', 'WALL_AM_FAST_MIN': 'api', 'WALL_PEAK_MIN': 'api', '_majority_flags': 'api', 'detect_song_features': 'api', 'SongAccumulator': 'accumulator', 'analyze_window': 'accumulator'}
_sys.modules[__name__].__class__ = _SplitPackage
