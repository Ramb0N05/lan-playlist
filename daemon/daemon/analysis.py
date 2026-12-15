"""D-524 (aendert D-519): evaluated audio analysis of the loopback PCM - key and BPM,
now computed with librosa (ISC license, the only new daemon dependency).

Privacy: only the evaluated values ever leave the daemon - track_key (0..11, C = 0,
Spotify convention), track_mode (1 = major, 0 = minor) and bpm (float). The heartbeat
transports exactly these fields; PCM or spectral data is never transported or stored.

Key detection: per captured 100 ms block a 12-dim chroma vector (librosa.feature.chroma_stft,
n_fft=4096, hop 512) is accumulated as a SUM over the whole song (constant 12 floats) plus a
rolling window of the last WINDOW_SEC blocks for the live estimate. The chroma profile is
correlated (Pearson) against the 24 Temperley-Kostka-Payne key profiles (12 major + 12 minor
rotations; Temperley 1999 / Kostka & Payne, "Tonal Harmony" - chosen over Krumhansl-Schmuckler
because it matches Spotify audio-features key/mode more often); the best correlation wins.

BPM: per block the onset-strength envelope (librosa.onset.onset_strength, positive spectral
flux, hop 512 ~ 11.6 ms) is appended to the accumulated envelope; tempo comes from
librosa.beat.beat_track on that envelope (dynamic-programming beat tracking, prior centered
at 120 BPM - the Ellis 2007 pattern, now on the librosa onset envelope instead of a hand-rolled
autocorrelation).

Incremental accumulation (D-524): the daemon no longer keeps a PCM ring buffer - per block only
the chroma vector and the onset values are accumulated, so the analysis memory is independent of
the song length in PCM terms (features are ~0.1% of the PCM size). The capture read stays the
only audio source (no second stream is opened). Live estimates refresh every ANALYSIS_INTERVAL_SEC
of audio from the rolling window; at a track change/stop the FINAL values are recomputed from the
full-song accumulation (SongAccumulator.final_estimate) and transported with the beat that
observes the change, before the accumulation is reset.
"""

from __future__ import annotations

import math
from collections import deque

import librosa
import numpy as np

# rolling analysis window and minimum amount of non-silent audio before estimating
WINDOW_SEC = 30.0
MIN_ANALYSIS_SEC = 10.0
# cadence of re-estimation while recording (in seconds of audio)
ANALYSIS_INTERVAL_SEC = 1.0
# an accumulation whose mean RMS is below this is silent -> no estimate at all
SILENCE_RMS = 0.01

# librosa feature geometry
HOP_LENGTH = 512  # ~11.6 ms at 44.1 kHz
N_FFT = 4096
CHROMA_BINS = 12

# Temperley-Kostka-Payne key profiles (Temperley 1999; Kostka & Payne, "Tonal Harmony"),
# index 0 = C. Chosen over Krumhansl-Schmuckler for a closer match to Spotify
# audio-features key/mode (D-524); validated by the 24-tonality corpus test.
TEMPERLEY_MAJOR = (5.0, 2.0, 3.5, 2.0, 4.5, 4.0, 2.0, 4.5, 2.0, 3.5, 1.5, 4.0)
TEMPERLEY_MINOR = (5.0, 2.0, 3.5, 4.5, 2.0, 4.0, 2.0, 4.5, 3.5, 2.0, 1.5, 4.0)

BPM_MIN = 60.0
BPM_MAX = 200.0


def _mono(samples, channels: int = 2) -> np.ndarray:
    """Downmix interleaved multi-channel samples to a 1-D float64 mono array."""
    arr = np.asarray(samples, dtype=np.float64)
    if arr.size == 0:
        return arr
    ch = int(channels) if channels and channels > 0 else 1
    if ch > 1 and arr.size % ch == 0:
        arr = arr.reshape(-1, ch).mean(axis=1)
    return arr


def chroma_block(mono: np.ndarray, sample_rate: int) -> np.ndarray:
    """12-dim pitch-class vector of ONE captured block (mean over the block's frames)."""
    mono = np.asarray(mono, dtype=np.float64)
    if mono.size == 0:
        return np.zeros(CHROMA_BINS, dtype=np.float64)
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


def estimate_key(chroma: np.ndarray) -> tuple[int, int] | None:
    """Best Temperley-Kostka-Payne template match of the chroma vector -> (key 0..11,
    mode 1=major/0=minor); None when the chroma is (near) flat (no tonal content)."""
    chroma = np.asarray(chroma, dtype=np.float64)
    if chroma.size != CHROMA_BINS or float(chroma.sum()) <= 0.0:
        return None
    if float(chroma.std()) <= 1e-12:
        return None
    best: tuple[float, int, int] | None = None
    for mode, profile in ((1, TEMPERLEY_MAJOR), (0, TEMPERLEY_MINOR)):
        prof = np.asarray(profile, dtype=np.float64)
        for rotation in range(12):
            rotated = np.roll(prof, rotation)  # rotation r -> tonic pitch class r
            score = _pearson(chroma, rotated)
            if best is None or score > best[0]:
                best = (score, rotation, mode)
    if best is None:
        return None
    return best[1], best[2]


def estimate_bpm_onset(onset_env: np.ndarray, sample_rate: int) -> float | None:
    """Tempo in BPM from an accumulated onset-strength envelope via librosa beat tracking
    (agissezive=False dynamic programming with a log-Gaussian prior around start_bpm)."""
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
    bpm = float(np.atleast_1d(tempo)[0])
    if not (BPM_MIN <= bpm <= BPM_MAX):
        return None
    return round(bpm, 2)


def _rms_ok(sum_sq: float, n: int) -> bool:
    return n > 0 and math.sqrt(sum_sq / n) >= SILENCE_RMS


class SongAccumulator:
    """D-524: incremental per-block feature accumulation for the current track - no PCM is
    kept. Total: chroma sum (12 floats) + onset envelope + sum of squares (for the silence
    gate). Window: the last WINDOW_SEC of per-block features for the live estimate."""

    def __init__(self, sample_rate: int, window_sec: float = WINDOW_SEC, min_sec: float = MIN_ANALYSIS_SEC):
        self._sr = int(sample_rate)
        self._window_sec = float(window_sec)
        self._min_sec = float(min_sec)
        self.reset()

    def reset(self) -> None:
        self._chroma_sum = np.zeros(CHROMA_BINS, dtype=np.float64)
        self._onset_all: list[np.ndarray] = []
        self._sum_sq = 0.0
        self._samples = 0
        self._window: deque[tuple[np.ndarray, np.ndarray, float, int]] = deque()  # (chroma, onset, rms_sq_sum, n)
        self._window_samples = 0

    @property
    def total_samples(self) -> int:
        return self._samples

    def feed(self, mono: np.ndarray) -> None:
        """Accumulate one captured block (mono PCM) - chroma + onset + energy."""
        mono = np.asarray(mono, dtype=np.float64)
        if mono.size == 0:
            return
        chroma = chroma_block(mono, self._sr)
        onset = onset_block(mono, self._sr)
        self._chroma_sum += chroma
        self._onset_all.append(onset)
        sq = float(np.sum(mono * mono))
        self._sum_sq += sq
        self._samples += int(mono.size)
        self._window.append((chroma, onset, sq, int(mono.size)))
        self._window_samples += int(mono.size)
        max_window = int(self._window_sec * self._sr)
        while self._window_samples > max_window and len(self._window) > 1:
            _, _, sq_old, n_old = self._window.popleft()
            self._window_samples -= n_old

    def _estimate(self, chroma: np.ndarray, onset: np.ndarray, sum_sq: float, samples: int) -> dict:
        out = {"track_key": None, "track_mode": None, "bpm": None}
        if samples < int(self._min_sec * self._sr):
            return out
        if not _rms_ok(sum_sq, samples):
            return out  # silent -> no estimate
        key = estimate_key(chroma)
        if key is not None:
            out["track_key"], out["track_mode"] = key
        bpm = estimate_bpm_onset(onset, self._sr)
        if bpm is not None:
            out["bpm"] = bpm
        return out

    def live_estimate(self) -> dict:
        """Estimate from the rolling window (last WINDOW_SEC of audio)."""
        if not self._window:
            return {"track_key": None, "track_mode": None, "bpm": None}
        chroma = np.sum([b[0] for b in self._window], axis=0)
        onset = np.concatenate([b[1] for b in self._window])
        sum_sq = sum(b[2] for b in self._window)
        return self._estimate(chroma, onset, sum_sq, self._window_samples)

    def final_estimate(self) -> dict:
        """End-of-song estimate from the FULL accumulation since the song start."""
        onset = np.concatenate(self._onset_all) if self._onset_all else np.zeros(0)
        return self._estimate(self._chroma_sum, onset, self._sum_sq, self._samples)


def analyze_window(pcm, sample_rate: int, channels: int = 2, min_sec: float = MIN_ANALYSIS_SEC) -> dict:
    """Compatibility wrapper: evaluate a whole PCM buffer at once via the accumulator."""
    acc = SongAccumulator(sample_rate, min_sec=min_sec)
    acc.feed(_mono(pcm, channels))
    return acc.final_estimate()
