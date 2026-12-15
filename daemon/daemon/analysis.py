"""D-519: evaluated audio analysis of the loopback PCM - key (tonality) and BPM.

Privacy: only the evaluated values ever leave the daemon - track_key (0..11, C = 0,
Spotify convention), track_mode (1 = major, 0 = minor) and bpm (float). The heartbeat
transports exactly these fields; PCM or spectral data is never transported or stored.

Key detection: pitch-class profile (chroma) from the FFT magnitude spectrum of the
captured audio, accumulated over a rolling window; the 12-dim chroma vector is
correlated (Pearson) against the 24 Krumhansl-Schmuckler key profiles (12 major +
12 minor rotations), the best correlation wins. Profiles: Krumhansl & Kessler (1982),
"Tonal consonance and..." / Krumhansl (1990) "Cognitive constraints..."; the
chroma-template matching follows the standard approach (e.g. librosa chroma +
Krumhansl templates, Temperley 2001).

BPM: onset envelope from the positive spectral flux on ~11.6 ms frames of the rolling
window, autocorrelation over the lags 300..1000 ms (60..200 BPM) with a harmonic sum
(1x + 0.5x 2x) and parabolic interpolation at the best peak, plus a log-Gaussian prior
around 120 BPM - the Ellis 2007 beat-tracking pattern
(https://www.ee.columbia.edu/~dpwe/pubs/Ellis07-beattrack.pdf) applied to the PCM
directly (replaces the RMS-block estimator estimate_bpm of D-505/D-511 in the backend).

numpy is a core daemon dependency for this module (daemon/pyproject.toml).
"""

from __future__ import annotations

import math

import numpy as np

# rolling analysis window and minimum amount of non-silent audio before estimating
WINDOW_SEC = 30.0
MIN_ANALYSIS_SEC = 10.0
# cadence of re-estimation while recording (in seconds of audio)
ANALYSIS_INTERVAL_SEC = 1.0
# a window whose mean RMS is below this is silent -> no estimate at all
SILENCE_RMS = 0.01

# Krumhansl-Schmuckler key profiles (Krumhansl & Kessler 1982), index 0 = C
KRUMHANSL_MAJOR = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
KRUMHANSL_MINOR = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)

BPM_MIN = 60.0
BPM_MAX = 200.0
BPM_MIN_LAG_MS = 300.0  # -> 200 BPM
BPM_MAX_LAG_MS = 1000.0  # -> 60 BPM
BPM_PRIOR_CENTER = 120.0
BPM_PRIOR_SIGMA = 0.9
# spectral-flux frame geometry for the onset envelope
FLUX_FRAME = 1024
FLUX_HOP = 512


def _mono(samples, channels: int = 2) -> np.ndarray:
    """Downmix interleaved multi-channel samples to a 1-D float64 mono array."""
    arr = np.asarray(samples, dtype=np.float64)
    if arr.size == 0:
        return arr
    ch = int(channels) if channels and channels > 0 else 1
    if ch > 1 and arr.size % ch == 0:
        arr = arr.reshape(-1, ch).mean(axis=1)
    return arr


def chroma_profile(pcm: np.ndarray, sample_rate: int) -> np.ndarray:
    """12-dim pitch-class profile (C = 0) of the mono PCM: FFT magnitude of overlapping
    4096-sample frames mapped onto the 12 pitch classes (equal-tempered, A4 = 440 Hz)."""
    chroma = np.zeros(12, dtype=np.float64)
    n = 4096
    if pcm.size < n:
        pcm = np.pad(pcm, (0, n - pcm.size))
    hop = n // 2
    window = np.hanning(n)
    freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)
    # only the musically relevant band contributes
    band = (freqs >= 55.0) & (freqs <= 5000.0)
    band_freqs = freqs[band]
    # pitch class of each FFT bin: midi = 69 + 12*log2(f/440), pc = midi mod 12 (C = 0)
    pcs = np.mod(np.rint(69.0 + 12.0 * np.log2(band_freqs / 440.0)), 12).astype(int)
    # 1/f weighting: higher pitch classes span more FFT bins per semitone and would
    # otherwise dominate the profile (log-frequency density bias)
    weights = 1.0 / band_freqs
    for start in range(0, pcm.size - n + 1, hop):
        mag = np.abs(np.fft.rfft(pcm[start : start + n] * window))
        chroma += np.bincount(pcs, weights=mag[band] * weights, minlength=12)
    return chroma


def _pearson(a: np.ndarray, b: np.ndarray) -> float:
    a = a - a.mean()
    b = b - b.mean()
    denom = math.sqrt(float(a @ a) * float(b @ b))
    if denom <= 0.0:
        return 0.0
    return float(a @ b) / denom


def estimate_key(chroma: np.ndarray) -> tuple[int, int] | None:
    """Best Krumhansl-Schmuckler template match of the chroma vector -> (key 0..11,
    mode 1=major/0=minor); None when the chroma is (near) flat (no tonal content)."""
    if chroma.size != 12 or float(chroma.sum()) <= 0.0:
        return None
    if float(chroma.std()) <= 1e-12:
        return None
    best: tuple[float, int, int] | None = None
    for mode, profile in ((1, KRUMHANSL_MAJOR), (0, KRUMHANSL_MINOR)):
        prof = np.asarray(profile, dtype=np.float64)
        for rotation in range(12):
            rotated = np.roll(prof, rotation)  # rotation r -> tonic pitch class r
            score = _pearson(chroma, rotated)
            if best is None or score > best[0]:
                best = (score, rotation, mode)
    if best is None:
        return None
    return best[1], best[2]


def _onset_envelope(pcm: np.ndarray, sample_rate: int) -> np.ndarray:
    """Positive spectral flux (onset strength) per FLUX_HOP frames (~11.6 ms at 44.1 kHz)."""
    n = FLUX_FRAME
    if pcm.size < n:
        return np.zeros(0)
    hop = FLUX_HOP
    window = np.hanning(n)
    frames = [pcm[s : s + n] * window for s in range(0, pcm.size - n + 1, hop)]
    mags = np.abs(np.fft.rfft(np.stack(frames), axis=1))
    flux = np.sum(np.maximum(0.0, mags[1:] - mags[:-1]), axis=1)
    return flux


def estimate_bpm(pcm: np.ndarray, sample_rate: int) -> float | None:
    """Tempo in BPM from the onset envelope: autocorrelation over the allowed lag range
    on the flux frame grid, harmonic sum (1x + 0.5x 2x), parabolic interpolation at the
    best peak, log-Gaussian prior around 120 BPM as tie-break (Ellis 2007 pattern)."""
    flux = _onset_envelope(pcm, sample_rate)
    if flux.size < 8:
        return None
    frame_ms = 1000.0 * FLUX_HOP / sample_rate
    lag_lo = max(2, int(BPM_MIN_LAG_MS / frame_ms))
    lag_hi = min(flux.size - 2, int(BPM_MAX_LAG_MS / frame_ms))
    if lag_hi <= lag_lo:
        return None
    f = flux - flux.mean()
    norm = float(f @ f)
    if norm <= 0.0:
        return None  # flat energy -> no onsets

    def ac(lag: int) -> float:
        return float(f[:-lag] @ f[lag:]) / norm

    lags = list(range(lag_lo, lag_hi + 1))
    scores = {lag: ac(lag) for lag in lags}
    # harmonic sum stabilizes the peak against double/half tempo
    harm = {lag: scores[lag] + (0.5 * scores[lag * 2] if lag * 2 in scores else 0.0) for lag in lags}
    best_lag = max(lags, key=lambda l: harm[l])
    # parabolic interpolation around the best grid point
    refined = float(best_lag)
    if best_lag - 1 in harm and best_lag + 1 in harm:
        denom = harm[best_lag - 1] - 2 * harm[best_lag] + harm[best_lag + 1]
        if denom < 0:
            delta = 0.5 * (harm[best_lag - 1] - harm[best_lag + 1]) / denom
            refined = best_lag + max(-1.0, min(1.0, delta))
    # octave candidates: half/double lag inside the allowed range, scored on the plain
    # autocorrelation; among strong candidates the shortest lag (fundamental) wins
    candidates = {refined}
    for factor in (0.5, 2.0):
        c = refined * factor
        if lag_lo <= c <= lag_hi:
            candidates.add(c)
    scored = []
    for lag in candidates:
        bpm = 60000.0 / (lag * frame_ms)
        if not (BPM_MIN <= bpm <= BPM_MAX):
            continue
        nearest = min(lags, key=lambda l: abs(l - lag))
        scored.append((lag, bpm, scores[nearest]))
    if not scored:
        return None
    max_score = max(s for _, _, s in scored)
    if max_score <= 0:
        return None
    strong = [c for c in scored if c[2] >= 0.5 * max_score]
    pool = strong or scored

    def prior(bpm: float) -> float:
        return math.exp(-0.5 * (math.log(bpm / BPM_PRIOR_CENTER) / BPM_PRIOR_SIGMA) ** 2)

    best = min(pool, key=lambda c: (c[0], -prior(c[1])))
    return best[1]


def analyze_window(pcm, sample_rate: int, channels: int = 2, min_sec: float = MIN_ANALYSIS_SEC) -> dict:
    """Evaluate the rolling PCM window -> {"track_key": int|None, "track_mode": int|None,
    "bpm": float|None}. Below min_sec of non-silent audio all values are None."""
    mono = _mono(pcm, channels)
    out = {"track_key": None, "track_mode": None, "bpm": None}
    if mono.size < int(min_sec * sample_rate):
        return out
    if float(np.sqrt(np.mean(mono * mono))) < SILENCE_RMS:
        return out  # silent window -> no estimate
    key = estimate_key(chroma_profile(mono, sample_rate))
    if key is not None:
        out["track_key"], out["track_mode"] = key
    bpm = estimate_bpm(mono, sample_rate)
    if bpm is not None:
        out["bpm"] = round(float(bpm), 2)
    return out
