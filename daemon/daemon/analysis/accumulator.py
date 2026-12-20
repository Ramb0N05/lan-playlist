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
from .key_bpm import *  # sibling (split module)
from .api import *  # sibling (split module)
from .primitives import _mono  # cross-ref (split fix)
from .primitives import _rms_ok  # cross-ref (split fix)
from .api import detect_song_features  # cross-ref (split fix)
from .api import _majority_flags  # cross-ref (split fix)

class SongAccumulator:
    """D-524/D-528: incremental per-block feature accumulation for the current track - no
    song-length PCM is kept, only a FIXED RING_SEC PCM ring. Total: chroma sum (12 floats) +
    onset envelope + sum of squares (for the silence gate). Window: the last WINDOW_SEC
    of per-block features for the live estimate. D-528a: the onset envelope is emitted on
    the global hop grid across block boundaries (frames whose center lies in the new block),
    so no flux frame is lost at a 100 ms boundary."""

    def __init__(self, sample_rate: int, window_sec: float = WINDOW_SEC, min_sec: float = MIN_ANALYSIS_SEC,
                 collect_feature_metrics: bool = False):
        self._sr = int(sample_rate)
        self._window_sec = float(window_sec)
        self._min_sec = float(min_sec)
        # D-580: opt-in raw per-window metric collection for the calibration harness
        # (daemon/tools/calibrate_features.py); default False -> production unchanged
        self._collect_feature_metrics = bool(collect_feature_metrics)
        # D-608: own lock - since the analysis worker thread (capture.py) feeds and
        # estimates while the heartbeat thread resets/finalizes, all accumulator state is
        # serialized here; long librosa calls run OUTSIDE the lock on snapshots
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._chroma_sum = np.zeros(CHROMA_BINS, dtype=np.float64)
            self._onset_all: list[np.ndarray] = []
            self._sum_sq = 0.0
            self._samples = 0
            self._window: deque[tuple[np.ndarray, np.ndarray, float, int]] = deque()  # (chroma, onset, rms_sq_sum, n)
            self._window_samples = 0
            # D-528a: fixed PCM ring + global hop-grid frame cursor for the continuous envelope
            self._pcm_ring = np.zeros(0, dtype=np.float64)
            self._next_frame_abs = 0  # absolute sample position up to which env frames are emitted
            # D-569/D-597: per-block song-feature flags (block_idx -> [flags]); D-597: every
            # block covered by a detection window gets that window's flags as one vote
            # (_feature_votes, cleared on reset like the flags); a block is emitted once ALL
            # its covering windows have fired, with the per-block majority over the votes
            self._feature_flags: dict[int, list[str]] = {}
            self._feature_votes: dict[int, list[tuple[str, ...]]] = {}
            # D-580: per-window raw metrics (center block -> metrics dict), opt-in only
            self._feature_metrics: dict[int, dict] = {}
            self._blocks_fed = 0

    @property
    def total_samples(self) -> int:
        with self._lock:
            return self._samples

    def _onset_ring(self, mono: np.ndarray) -> np.ndarray:
        """D-568 (aendert D-528a): onset envelope frames of the current window whose center
        lies in the new block (global hop grid) - appended to the accumulated envelope.
        INCREMENTAL: the envelope of the new frames is computed from a small hop-aligned
        context tail of the ring plus the new block only, never from the whole ring, so
        the per-block cost is O(block) and NOT proportional to RING_SEC. The emitted frames
        are identical to a full-ring computation: every frame whose center lies in the new
        block has its full n_fft window inside tail+block (the right edge is zero-padded
        exactly like the ring, which also ends at the block end)."""
        ring_max = int(RING_SEC * self._sr)
        block_end = self._samples + mono.size  # absolute sample index at the end of this block
        buf = np.concatenate([self._pcm_ring, mono])
        # trim the ring to a HOP-aligned start (at most ring_max samples): then every env
        # frame center ring_start + j*HOP_LENGTH sits on one global hop grid (uniform rate)
        start_off = max(0, buf.size - ring_max)
        aligned_off = math.ceil(start_off / HOP_LENGTH) * HOP_LENGTH  # hop-aligned, <= ring_max kept
        self._pcm_ring = buf[aligned_off:]
        ring_start = block_end - self._pcm_ring.size  # absolute index of ring[0], a hop multiple
        # incremental onset: context tail long enough that every frame centered in the new
        # block has its full n_fft window inside tail + new block; hop-aligned tail start
        # keeps the global hop grid (ring_start and ctx_off are hop multiples)
        ctx_len = N_FFT + int(mono.size)  # n_fft//2 before + block + n_fft//2 after the block start
        ctx_off = max(0, (self._pcm_ring.size - ctx_len) // HOP_LENGTH * HOP_LENGTH)
        small = np.concatenate([self._pcm_ring[ctx_off:], mono])
        small_start = ring_start + ctx_off  # absolute index of small[0], a hop multiple
        env = librosa.onset.onset_strength(y=small, sr=self._sr, hop_length=HOP_LENGTH)
        # frame j has its center at absolute position small_start + j*HOP_LENGTH; emit the
        # frames whose center lies in this block (=> envelope at the true sr/HOP rate)
        j0 = max(0, math.ceil((self._next_frame_abs - small_start) / HOP_LENGTH))
        j1 = min(env.size, math.ceil((block_end - small_start) / HOP_LENGTH))
        self._next_frame_abs = block_end
        if j1 <= j0:
            return np.zeros(0, dtype=np.float64)
        return np.asarray(env[j0:j1], dtype=np.float64)

    def feed(self, mono: np.ndarray, block_idx: int | None = None) -> None:
        """Accumulate one captured block (mono PCM) - chroma + ring-based onset + energy.
        D-569/D-597: `block_idx` is the capture-side 100 ms block index; every
        FEATURE_STRIDE_BLOCKS-th fed block the song features of the RING_SEC window are
        evaluated and EVERY block covered by that window gets the flags as one vote; a
        block is emitted (majority over all its covering-window votes) once its last
        covering window has fired (block b is covered by windows ending at block_idx in
        [b, b + ring_blocks - 1]). D-608: runs on the analysis worker thread; all state
        access is serialized by the accumulator lock (the librosa calls included - the
        worker thread is allowed to be slow, the capture read loop is not)."""
        mono = np.asarray(mono, dtype=np.float64)
        if mono.size == 0:
            return
        with self._lock:
            chroma = chroma_block(mono, self._sr)
            onset = self._onset_ring(mono)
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
            self._blocks_fed += 1
            if (
                block_idx is not None
                and self._blocks_fed % FEATURE_STRIDE_BLOCKS == 0
                and self._pcm_ring.size >= int(FEATURE_MIN_WINDOW_SEC * self._sr)
            ):
                block_frames = max(1, self._sr // 10)
                ring_blocks = max(1, int(round(self._pcm_ring.size / block_frames)))
                win_onset = np.concatenate([b[1] for b in list(self._window)[-ring_blocks:]])
                # D-580: return_metrics only when the calibration harness opted in
                res = detect_song_features(self._pcm_ring, win_onset, self._sr, return_metrics=self._collect_feature_metrics)
                flags, metrics = res if self._collect_feature_metrics else (res, None)
                # D-597: aggregate over ALL blocks this window covers (window ends at
                # block_idx, covers [block_idx - ring_blocks + 1, block_idx]); each covered
                # block collects the window's flags as one vote
                lo = int(block_idx) - ring_blocks + 1
                for b in range(max(0, lo), int(block_idx) + 1):
                    self._feature_votes.setdefault(b, []).append(tuple(flags))
                # a block is emitted once its LAST covering window has fired
                # (b <= block_idx - ring_blocks + 1): majority over all its votes. Only once
                # the ring is FULL - with a growing ring the early blocks are still covered
                # by later windows and must not be emitted prematurely
                # the ring is hop-aligned, so its size can sit a few frames below RING_SEC*sr;
                # fullness is decided on the block grid instead
                ring_full = ring_blocks >= max(1, int(round(RING_SEC * self._sr / block_frames)))
                if ring_full:
                    emit_upto = int(block_idx) - ring_blocks + 1
                    for b in [b for b in self._feature_votes if b <= emit_upto]:
                        votes = self._feature_votes.pop(b)
                        self._feature_flags[b] = _majority_flags(votes)
                        if metrics is not None:
                            self._feature_metrics[b] = metrics

    def take_feature_flags(self) -> dict[int, list[str]]:
        """D-569/D-597: return the accumulated per-block feature flags and clear them
        (called by the capture after each fed block; the flags are transported as
        evaluated values in the heartbeat). Each block appears once, with the majority
        over all its covering windows (D-597)."""
        with self._lock:
            out = self._feature_flags
            self._feature_flags = {}
            return out

    def take_feature_metrics(self) -> dict[int, dict]:
        """D-580: return the accumulated per-window raw feature metrics and clear them
        (calibration harness only; empty unless collect_feature_metrics was enabled)."""
        with self._lock:
            out = self._feature_metrics
            self._feature_metrics = {}
            return out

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
        """Estimate from the rolling window (last WINDOW_SEC of audio). D-608: takes a
        snapshot of the window under the accumulator lock and computes OUTSIDE it, so a
        concurrent reset() (track change) can never race the concatenation."""
        with self._lock:
            if not self._window:
                return {"track_key": None, "track_mode": None, "bpm": None}
            chroma = np.sum([b[0] for b in self._window], axis=0)
            onset = np.concatenate([b[1] for b in self._window])
            sum_sq = sum(b[2] for b in self._window)
            samples = self._window_samples
        return self._estimate(chroma, onset, sum_sq, samples)

    def final_estimate(self) -> dict:
        """End-of-song estimate from the FULL accumulation since the song start.
        D-608: snapshot under the lock, estimation outside it (same race guard as
        live_estimate)."""
        with self._lock:
            onset = np.concatenate(list(self._onset_all)) if self._onset_all else np.zeros(0)
            chroma = self._chroma_sum.copy()
            sum_sq = self._sum_sq
            samples = self._samples
        return self._estimate(chroma, onset, sum_sq, samples)


def analyze_window(pcm, sample_rate: int, channels: int = 2, min_sec: float = MIN_ANALYSIS_SEC) -> dict:
    """Compatibility wrapper: evaluate a whole PCM buffer via the accumulator, fed in
    100 ms blocks exactly like the capture read (the analysis is block-driven)."""
    acc = SongAccumulator(sample_rate, min_sec=min_sec)
    mono = _mono(pcm, channels)
    block = max(1, int(sample_rate) // 10)  # 100 ms
    for start in range(0, mono.size, block):
        acc.feed(mono[start : start + block])
    return acc.final_estimate()

