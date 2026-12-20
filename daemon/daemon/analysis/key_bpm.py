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

from .primitives import *  # sibling (split module)
from .primitives import _autocorr  # cross-ref (split fix)
from .primitives import _pearson  # cross-ref (split fix)
from .primitives import _interp_ac  # cross-ref (split fix)
from .primitives import chroma_block  # cross-ref (split fix)
from .primitives import onset_block  # cross-ref (split fix)

KRUMHANSL_MAJOR = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)


KRUMHANSL_MINOR = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)


TEMPERLEY_MAJOR = (5.0, 2.0, 3.5, 2.0, 4.5, 4.0, 2.0, 5.0, 2.0, 3.5, 1.5, 4.0)


TEMPERLEY_MINOR = (5.0, 2.0, 3.5, 4.5, 2.0, 4.0, 2.0, 5.0, 3.5, 2.0, 1.5, 4.0)


KEY_PROFILE_SETS = (
    (2.0, KRUMHANSL_MAJOR, KRUMHANSL_MINOR),
    (1.0, TEMPERLEY_MAJOR, TEMPERLEY_MINOR),
)


BPM_MIN = 60.0


BPM_MAX = 240.0  # D-564 (R5, aendert D-528): uptempo/frenchcore reach 200-230+, so the range now spans 60..240


def estimate_key(chroma: np.ndarray) -> tuple[int, int] | None:
    """Best weighted profile-ensemble match of the chroma vector -> (key 0..11,
    mode 1=major/0=minor); None when the chroma is (near) flat (no tonal content)."""
    chroma = np.asarray(chroma, dtype=np.float64)
    if chroma.size != CHROMA_BINS or float(chroma.sum()) <= 0.0:
        return None
    if float(chroma.std()) <= 1e-12:
        return None
    scores: dict[tuple[int, int], float] = {}
    for weight, major_prof, minor_prof in KEY_PROFILE_SETS:
        for mode, profile in ((1, major_prof), (0, minor_prof)):
            prof = np.asarray(profile, dtype=np.float64)
            for rotation in range(12):
                rotated = np.roll(prof, rotation)  # rotation r -> tonic pitch class r
                key = (rotation, mode)
                scores[key] = scores.get(key, 0.0) + weight * _pearson(chroma, rotated)
    best_key, _ = max(scores.items(), key=lambda kv: kv[1])
    return best_key


def estimate_bpm_onset(onset_env: np.ndarray, sample_rate: int) -> float | None:
    """D-528b (aendert D-564, D-582): tempo in BPM from the continuous onset envelope. librosa
    beat tracking (dynamic programming) gives the base estimate b0; the metrical level is
    then resolved over the whole 60..240 BPM range (D-564: BPM_MAX raised to 240 for
    uptempo/frenchcore) by autocorrelation strength (Ellis-style comb idea). D-582: the
    candidate set {b, 2b, b/2, 3b/2, 2b/3} is EXPANDED with the local maxima of the
    full-range autocorrelation grid (0.5 BPM steps over 60..240) - the set is never shrunk.
    The fundamental period is the highest-BPM candidate whose autocorrelation reaches
    FUNDAMENTAL_STRENGTH_SHARE (0.7 since D-564) of the strongest candidate. Selection is
    by strength, never by proximity to 120 BPM."""
    env = np.asarray(onset_env, dtype=np.float64)
    if env.size < 8:
        return None
    frame_sec = HOP_LENGTH / float(sample_rate)
    min_frames = max(8, int(6.0 / frame_sec))  # ~6 s of envelope is enough for beat tracking
    if env.size < min_frames:
        return None
    if float(env.std()) <= 1e-12:
        return None  # flat envelope -> no onsets
    tempo, _beats = librosa.beat.beat_track(
        onset_envelope=env, sr=sample_rate, hop_length=HOP_LENGTH, start_bpm=120.0, trim=False,
    )
    b0 = float(np.atleast_1d(tempo)[0])
    if not (BPM_MIN <= b0 <= BPM_MAX):
        return None
    ac = _autocorr(env)
    if ac is None:
        return round(b0, 2)
    fs = float(sample_rate) / HOP_LENGTH  # envelope frames per second (ring -> true hop grid)
    # D-582 (aendert D-564): the candidate set is EXPANDED (never shrunk) with the local
    # maxima of the full-range 60..240 BPM autocorrelation grid (0.5 BPM steps), so metrical
    # levels that are not simple multiples of the beat_track estimate b0 can win by
    # strength - measured on 13-songs + GiantSteps+ + GTZAN + Extended Ballroom: only
    # STRONG peaks (>= GRID_PEAK_SHARE of the grid max) are added, otherwise dense shoulder
    # peaks win the highest-qualifying selection a few BPM above the true tempo and
    # regress GiantSteps+ (0.83 -> 0.69 unfiltered, ~baseline at 0.9) while GTZAN and
    # Extended Ballroom still gain (ablation: ballroom w3 0.35->0.44, gtzan 0.51->0.54).
    # The D-564 uptempo behavior is unchanged (the 220 BPM click keeps winning: its lag
    # still qualifies at share 0.7 and no higher strong grid peak qualifies).
    cand_ac: dict[float, float] = {}
    for c in (b0, b0 * 2, b0 / 2, b0 * 1.5, b0 * 2 / 3):
        if BPM_MIN <= c <= BPM_MAX:
            cand_ac[round(c, 2)] = _interp_ac(ac, 60.0 / c * fs)
    grid = [BPM_MIN + 0.5 * i for i in range(int((BPM_MAX - BPM_MIN) / 0.5) + 1)]
    gac = [_interp_ac(ac, 60.0 / g * fs) for g in grid]
    gmax = max(gac) if gac else 0.0
    # D-582: only STRONG grid peaks (>= GRID_PEAK_SHARE of the grid max) are added - dense weak
    # shoulder peaks would otherwise win the highest-qualifying selection a few BPM above the
    # true tempo and regress GiantSteps+ (measured 0.83 -> 0.69 unfiltered, ~baseline at 0.9)
    for i in range(1, len(grid) - 1):
        if gac[i] >= gac[i - 1] and gac[i] > gac[i + 1] and gac[i] >= GRID_PEAK_SHARE * gmax:
            b = round(grid[i], 2)
            if b not in cand_ac or gac[i] > cand_ac[b]:
                cand_ac[b] = gac[i]
    cands = sorted(cand_ac, reverse=True)
    if not cands:
        return round(b0, 2)

    def strength(c: float) -> float:
        return cand_ac[c]

    mx = max(strength(c) for c in cands)
    best = next((c for c in cands if strength(c) >= FUNDAMENTAL_STRENGTH_SHARE * mx), cands[-1])
    # parabolic interpolation around the chosen lag for sub-frame precision; D-564: the
    # integer anchor is the LOCAL autocorrelation maximum within +-2 frames of the candidate
    # lag (round() alone can sit on the slope of a smeared onset peak and shift the
    # refined tempo by several BPM at 200+ BPM, where one frame is ~4 BPM)
    lag = 60.0 / best * fs
    lo = max(1, int(math.floor(lag)) - 2)
    hi = min(ac.size - 1, int(math.ceil(lag)) + 2)
    i = max(range(lo, hi + 1), key=lambda k: float(ac[k]))
    if 0 < i < ac.size - 1:
        y0, y1, y2 = float(ac[i - 1]), float(ac[i]), float(ac[i + 1])
        d = y0 - 2 * y1 + y2
        if d != 0:
            sh = 0.5 * (y0 - y2) / d
            if abs(sh) <= 1:
                lag = i + sh  # D-564: the shift is relative to the integer anchor i, not to lag
    bpm = 60.0 / (lag / fs)
    if not (BPM_MIN <= bpm <= BPM_MAX):
        return round(b0, 2)
    return round(bpm, 2)

