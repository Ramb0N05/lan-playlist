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


WINDOW_SEC = 30.0


MIN_ANALYSIS_SEC = 10.0


ANALYSIS_INTERVAL_SEC = 1.0


SILENCE_RMS = 0.01


HOP_LENGTH = 512  # ~11.6 ms at 44.1 kHz


N_FFT = 4096


CHROMA_BINS = 12


RING_SEC = 10.0


FUNDAMENTAL_STRENGTH_SHARE = 0.7


GRID_PEAK_SHARE = 0.9


def _mono(samples, channels: int = 2) -> np.ndarray:
    """Downmix interleaved multi-channel samples to a 1-D float64 mono array."""
    arr = np.asarray(samples, dtype=np.float64)
    if arr.size == 0:
        return arr
    ch = int(channels) if channels and channels > 0 else 1
    if ch > 1 and arr.size % ch == 0:
        arr = arr.reshape(-1, ch).mean(axis=1)
    return arr


CHROMA_SILENCE_RMS = 1e-4


def chroma_block(mono: np.ndarray, sample_rate: int) -> np.ndarray:
    """12-dim pitch-class vector of ONE captured block (mean over the block's frames).
    D-598 (aendert K10): silent/empty blocks are caught early (RMS < CHROMA_SILENCE_RMS
    -> zero vector, NO chroma_stft call) - an all-zero spectrum is what makes librosa's
    pitch_tuning emit "Trying to estimate tuning from empty frequency set"
    (librosa/core/pitch.py:104), and the early return prevents exactly that. The default
    tuning estimation is kept for non-silent blocks on purpose: forcing tuning=0.0
    measurably regresses the calibrated key detection (C-major chord fixture reads as
    E, test_capture_analysis_accumulates_incrementally_and_reports_values; the D-581/
    D-590 corpus was calibrated with librosa's default tuning estimation)."""
    mono = np.asarray(mono, dtype=np.float64)
    if mono.size == 0:
        return np.zeros(CHROMA_BINS, dtype=np.float64)
    if float(np.sqrt(np.mean(mono * mono))) < CHROMA_SILENCE_RMS:
        return np.zeros(CHROMA_BINS, dtype=np.float64)  # D-598: silent block -> zeros, no warning
    if mono.size < N_FFT:
        mono = np.pad(mono, (0, N_FFT - mono.size))
    c = librosa.feature.chroma_stft(y=mono, sr=sample_rate, n_fft=N_FFT, hop_length=HOP_LENGTH)
    return np.asarray(c.mean(axis=1), dtype=np.float64)


def onset_block(mono: np.ndarray, sample_rate: int) -> np.ndarray:
    """Onset-strength envelope (positive spectral flux) of ONE captured block."""
    mono = np.asarray(mono, dtype=np.float64)
    if mono.size < N_FFT:
        if mono.size == 0:
            return np.zeros(0, dtype=np.float64)
        mono = np.pad(mono, (0, N_FFT - mono.size))
    env = librosa.onset.onset_strength(y=mono, sr=sample_rate, hop_length=HOP_LENGTH)
    return np.asarray(env, dtype=np.float64)


def _pearson(a: np.ndarray, b: np.ndarray) -> float:
    a = a - a.mean()
    b = b - b.mean()
    denom = math.sqrt(float(a @ a) * float(b @ b))
    if denom <= 0.0:
        return 0.0
    return float(a @ b) / denom


def _autocorr(env: np.ndarray) -> np.ndarray | None:
    """Normalized autocorrelation of the mean-centered envelope (FFT-based)."""
    e = np.asarray(env, dtype=np.float64)
    e = e - e.mean()
    n = e.size
    nfft = 1 << (2 * n - 1).bit_length()
    ac = np.fft.irfft(np.abs(np.fft.rfft(e, nfft)) ** 2)[:n]
    if ac[0] <= 0:
        return None
    return ac / ac[0]


def _interp_ac(ac: np.ndarray, x: float) -> float:
    """Linear interpolation of the autocorrelation at a fractional lag."""
    i = int(math.floor(x))
    f = x - i
    if 0 <= i and i + 1 < ac.size:
        return float(ac[i] * (1 - f) + ac[i + 1] * f)
    return 0.0


def _rms_ok(sum_sq: float, n: int) -> bool:
    return n > 0 and math.sqrt(sum_sq / n) >= SILENCE_RMS


def _spectral_flatness(power: np.ndarray) -> np.ndarray:
    """Per-frame spectral flatness (geometric/arithmetic mean of the power spectrum)."""
    p = np.asarray(power, dtype=np.float64) + 1e-12
    return np.exp(np.mean(np.log(p), axis=0)) / np.mean(p, axis=0)


def _consec_corr(power: np.ndarray) -> float:
    """Mean Pearson correlation of consecutive frame spectra (spectral stationarity)."""
    X = np.asarray(power, dtype=np.float64)
    X = X - X.mean(axis=1, keepdims=True)
    num = (X[:, :-1] * X[:, 1:]).sum(axis=0)
    den = np.sqrt((X[:, :-1] ** 2).sum(axis=0) * (X[:, 1:] ** 2).sum(axis=0)) + 1e-12
    return float(np.mean(num / den))


def _env_autocorr_at(env: np.ndarray, lag_frames: float) -> float:
    """Normalized autocorrelation of the envelope at a fractional lag (linear interp)."""
    e = np.asarray(env, dtype=np.float64)
    e = e - e.mean()
    den = float((e * e).sum())
    if den <= 0.0 or e.size < 2:
        return 0.0
    i = int(math.floor(lag_frames))
    f = lag_frames - i
    if i < 1 or i + 1 >= e.size:
        return 0.0
    a1 = float((e[:-i] * e[i:]).sum() / den)
    a2 = float((e[: -(i + 1)] * e[i + 1 :]).sum() / den)
    return a1 * (1.0 - f) + a2 * f


def _xcorr_at(a: np.ndarray, b: np.ndarray, lag_frames: float) -> float:
    """D-588: normalized cross-correlation corr(a[t], b[t+lag]) of two envelopes at a
    fractional lag (linear interp between the two neighbouring integer lags)."""
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    n = min(a.size, b.size)
    if n < 4:
        return 0.0
    a = a[:n] - a[:n].mean()
    b = b[:n] - b[:n].mean()
    i = int(math.floor(lag_frames))
    f = lag_frames - i
    if i < 0 or i + 1 >= n:
        return 0.0
    da = float((a * a).sum())
    if da <= 0.0:
        return 0.0
    c1 = float((a[: n - i] * b[i:]).sum()) / math.sqrt(da * float((b[i:] ** 2).sum()) + 1e-12)
    c2 = float((a[: n - i - 1] * b[i + 1 :]).sum()) / math.sqrt(da * float((b[i + 1 :] ** 2).sum()) + 1e-12)
    return c1 * (1.0 - f) + c2 * f

