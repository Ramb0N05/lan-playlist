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

# D-528: fixed PCM ring for a continuous onset envelope across the 100 ms block boundaries
# (constant memory, independent of song length; only evaluated values ever leave the daemon)
# D-568 (aendert D-528): RING_SEC 2.0 -> 10.0 - the ring is now also the feature-detection
# window (D-569). ~3.5 MB float64 mono at 44.1 kHz, still constant. The per-block onset
# cost does NOT grow with the ring: _onset_ring computes only the new frames from a small
# hop-aligned context tail (incremental, D-568), never the whole 10 s window per block.
RING_SEC = 10.0
# D-528b: a metrical candidate counts as fundamental when its autocorrelation strength
# reaches this share of the strongest candidate's strength. D-564 (aendert D-528b):
# lowered 0.9 -> 0.7 - for click-like uptempo envelopes the autocorrelation at the
# DOUBLE period exceeds the one at the true period (measured 0.73 vs 0.94 at 220 BPM),
# so with 0.9 the 200..240 candidates lost against their half-tempo rival and uptempo
# was read at half tempo; at 0.7 the true-period candidates (>= 0.73 of max) win while
# half-period candidates of slower tempos stay near 0 and keep losing (84 -> 84,
# 120 -> 120 verified by the pinned tests)
FUNDAMENTAL_STRENGTH_SHARE = 0.7
# D-582: a grid peak joins the candidate set only at this share of the full-grid max
# (measured on the four corpora: unfiltered peaks regress GiantSteps+ BPM accuracy,
# 0.9 keeps it at baseline while still lifting GTZAN/Extended Ballroom)
GRID_PEAK_SHARE = 0.9

# Key profiles, index 0 = C. D-528c: a fixed weighted ENSEMBLE of the two published
# profile sets Krumhansl-Schmuckler (Krumhansl & Kessler 1982) and Temperley-Kostka-Payne
# (Temperley et al. 1999), weights 2:1. Measured against the 24-tonality synthetic corpus
# and the four reference songs on the accumulated block chroma: Krumhansl alone 24/24 +
# 3/4 refs but misreads a plain C-major triad as E minor; Temperley alone 24/24 + 1/4 refs;
# the 2:1 ensemble keeps 24/24, reads the triads correctly and reaches 3/4 refs (the remaining
# reference deviation is the documented relative-key ambiguity, see test_analysis.py). An
# ensemble of published profiles with fixed weights is a generic model parameter, not a
# song-specific rule.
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

# --- D-569/D-597: per-block song-feature flags (evaluated values only - song-feature
# recognition, NOT genre classification and NOT song identification; only the flag names
# ever leave the daemon). Detection runs on the RING_SEC PCM window, throttled to every
# FEATURE_STRIDE_BLOCKS-th fed block. D-597: the window's flag set is aggregated into
# EVERY block the window covers (one vote per window per block); a block's flag set is
# the strict majority over all its covering windows and is emitted once the last
# covering window has fired (~ring_blocks later). FEATURE_STRIDE_BLOCKS scales with
# RING_SEC (RING_SEC / 2), so the amortized per-block detection cost stays at the
# order of one 2 s window transform per block, independent of RING_SEC.
FEATURE_FLAG_ZAAG = "zaag"
FEATURE_FLAG_TRIPLET_KICK = "triplet_kick"
FEATURE_FLAG_REVERSE_BASS = "reverse_bass"
FEATURE_FLAG_METAL_WALL = "metal_wall"
FEATURE_FLAGS = (FEATURE_FLAG_ZAAG, FEATURE_FLAG_TRIPLET_KICK, FEATURE_FLAG_REVERSE_BASS, FEATURE_FLAG_METAL_WALL)
FEATURE_STRIDE_BLOCKS = max(1, int(round(RING_SEC / 2.0)))  # D-569: 5 at RING_SEC = 10
FEATURE_MIN_WINDOW_SEC = 2.0  # D-569: below this window length no feature detection runs

ZAAG_BAND_HZ = (1000.0, 4000.0)  # D-569: zaag distortion-density band (~1-4 kHz)
BASS_BAND_HZ = (20.0, 160.0)  # D-569: bass/offbeat-bass band
WALL_BAND_HZ = (500.0, 5000.0)  # D-569: distorted guitar wall band
ZAAG_FLATNESS_MIN = 0.05  # D-569: spectral flatness of the zaag band (dense harmonic stack)
# D-586 (aendert D-569, kalibriert am 16-Song-Korpus feature_manifest.json): the published
# D-569 thresholds fired zaag on 2585/6834 non-zaag windows incl. 158/296 BFG-absent scream
# windows (the z_wob >= 8 path alone satisfied flatness+AM) and missed 563/751 zaag windows.
# New operating point (window level, margins in cluster gaps, measured on the corpus):
# P=0.30 R=0.56 F1=0.39, 0 false positives on the BFG zaag_absent ranges, every zaag song
# fires on 37-81% of its labeled windows. Two new generic metrics: z_peak (peakiness of the
# mean zaag-band spectrum - a pitched harmonic stack is peaky, screams/noise are not) and
# z_am_fast (autocorr of the ~1 s-detrended band envelope at the beat lag - beat-locked AM
# of the fast gating; scream envelopes are phrase-level, their detrended beat-lag autocorr
# stays below 0.16 on the corpus).
ZAAG_STATIONARITY_MIN = 0.90  # D-586: was 0.70 - zaag band spectra are highly stationary (pos q05 0.88)
ZAAG_AM_LOCK_MIN = 0.35  # D-586: was 0.50 - band-energy autocorr at the beat lag
ZAAG_AM_FAST_MIN = 0.17  # D-586: detrended band-env autocorr at the beat lag (scream guard; BFG max 0.16)
ZAAG_PULSE_MIN = 0.20  # D-586: was 0.30 - onset autocorr at the beat lag
ZAAG_SUSTAIN_MIN = 0.10  # D-586: was 0.25 - mean/peak of the zaag-band envelope
ZAAG_FM_WOBBLE_MIN = 20.0  # D-586: was 8.0 - std (bins) of the dominant zaag-band bin (microwave wobble)
ZAAG_MICROWAVE_SUSTAIN_MIN = 0.50  # D-586: sustained pure-tone wobble (synthetic FM sine), blocks click trains
ZAAG_MICROWAVE_STAT_MIN = 0.93  # D-586: microwave branch: highly stationary band (real MICROWAVE q05 0.94, BFG max 0.93)
ZAAG_MICROWAVE_PEAK_MIN = 8.0  # D-586: microwave branch: peaky mean band spectrum (MICROWAVE q05 18.4, BFG max 7.9)
TRIPLET_BPM_MIN = 120.0  # D-587 (aendert D-569): gate on the DETECTED bpm (tekk rates 120..190,
TRIPLET_BPM_MAX = 190.0  # bpm_tendency-aware - the lag is taken from the detected bpm, not from an
# independent scan argmax, so a wrong double/half-time reading cannot create phantom third-lags)
TRIPLET_AC_MIN = 0.45  # D-587 (was 0.40): autocorr strength at the detected beat lag L (corpus: pos q25 0.38 / neg q95 0.72 overlap, 0.45 sits in the gap with margin)
TRIPLET_AC3_MIN = 0.15  # D-587 (ersetzt TRIPLET_RATIO_MIN=0.50): autocorr at the best third-lag
# (max of ac(L/3), ac(2L/3)), ABSOLUTE - a real 3er grid excites both third-lags (Homicide/TOZA
# corpus med 0.23/0.22) while noise/metal chug reaches high ac3 only at low ac1 (ratio unstable)
TRIPLET_HALF_MAX = 0.10  # D-587: ac(L/2) must stay low - a true 3-per-beat grid has no strong
# half-lag; straight 8th-note patterns (most 4/4-kick negatives, Drilla Killa's labeled sections)
# show ac(L/2) >= 0.2 and are rejected by this generic guard
# D-588 (aendert D-569, kalibriert am 16-Song-Korpus feature_manifest.json + labels.txt, nur
# reverse_bass angefasst): die alte Offbeat-Metrik (offbeat_ratio = mittlere Bass-Energie in
# den Offbeat-Phasen 0.25..0.75 / mittlere Bass-Energie ueber alle Phasen, Schwelle 1.10)
# trennt NICHT - ihr Nenner ist die mittlere Bass-Energie, und fuer JEDES pulsierende Signal
# liegt das Verhaeltnis nahe 1 (gemessen: pos med 1.00, neg med 1.00, q95 pos 1.34 / neg 1.28).
# Neue generische Metriken auf der Bass-Band-Huellkurve b_env vs. Beat-Lag L = 60/bpm*fs:
# rb_bac_l/rb_bac_half (Autokorrelation von b_env bei L und L/2 - ein Reverse-Bass pulsiert
# einmal pro Beat, verschoben um eine halbe Beat, also bac(L) hoch und bac(L/2) niedrig),
# rb_x0/rb_xhalf/rb_xl (normierte Kreuzkorrelation b_env vs. Onset-Huelle bei 0, L/2, L - die
# Bass-Impulse sitzen beim Reverse-Bass um L/2 gegen die Kick-Onsets verschoben) und
# rb_z0/rb_zhalf (dasselbe gegen die 1-4-kHz-Bandhuellkurve - fuer Songs, deren Onset-Huelle
# von den Bass-Onsets selbst dominiert wird). Entscheidungsregel (Operating Point mit Abstand
# in den Cluster-Gaps, Fenstermitten-Labels, 7457 Fenster / 969 pos im BPM-Gate):
# (bac_L - bac_half) >= 0.20 UND x0 <= 0.0 UND (xhalf - max(x0, xL) >= 0.03 ODER
# zhalf - z0 >= 0.25), dazu unveraendert BPM-Gate 140..170, pulse >= 0.30, bass_share >= 0.05.
# Ergebnis Korpus (finaler Code, calibrate_features.py): P=0.620 R=0.638 F1=0.629 (alt: P=0.452 R=0.305 F1=0.364); alle drei positiven
# Songs feuern (Heartbeat 94%, Moment Of Creation 64%, Make It Loud 50% ihrer gelabelten
# Fenster), FP v.a. in Zaag/Triplet-Uptempo (Numb/Homicide/Drilla Killa). REVERSE_BASS_OFFBEAT_MIN
# entfaellt; offbeat_ratio bleibt als Metrik (Kalibrierungs-Harness) berechnet, geht aber nicht
# mehr in die Entscheidung ein.
REVERSE_BASS_BDIFF_MIN = 0.20  # D-588: ac_bass(L) - ac_bass(L/2) - Bass pulsiert 1x pro Beat
REVERSE_BASS_X0_MAX = 0.0  # D-588: bass-onset cross-corr at lag 0 must stay non-positive (not on-beat)
REVERSE_BASS_XDISP_MIN = 0.03  # D-588: xcorr(bass, onset, L/2) - max(xcorr@0, xcorr@L)
REVERSE_BASS_ZDISP_MIN = 0.25  # D-588: xcorr(bass, zaag-band, L/2) - xcorr(bass, zaag-band, 0)
REVERSE_BASS_SHARE_MIN = 0.05  # D-569: bass-band share of the total energy (a real bass line)
REVERSE_BASS_BPM_MIN = 140.0  # D-569: characteristic range 150-160 BPM
REVERSE_BASS_BPM_MAX = 170.0
REVERSE_BASS_PULSE_MIN = 0.30  # D-569: a kick pulse must exist at all
# D-589 (aendert D-569, kalibriert am 16-Song-Korpus feature_manifest.json + labels.txt, nur
# metal_wall angefasst): die D-569-Regel (wall_share >= 0.50 UND wall_flat >= 0.30 UND
# pulse < 0.30) trennt NICHT - gemessen am Korpus: pos wall_share med 0.198 (q95 0.404) vs
# neg med 0.233, und pos pulse med 0.471 (Metall-Chug ist beat-verriegelt!) vs neg med 0.349,
# d.h. F1=0.000 mit 60 FP. Neu kalibriert (Fenstermitten-Labels, 8-Song-Ext-Metriken +
# Voll-Korpus): metal_wall = spektral flaches (verzerrtes, rauschartiges) Wand-Band
# (wall_flat >= 0.32; pos q25 0.338 / zaag-neg q95 ~0.36) MIT beat-verriegeltem Puls
# (pulse >= 0.25 an der erkannten BPM; pos med 0.471) UND beat-verriegelter schneller AM
# im 1-4-kHz-Band (z_am_fast >= 0.05 - Schrei-/Phrasen-Guard, BFG-zaag_absent max 0.16,
# Zaag-Songs med ~0.05). WALL_ENERGY_SHARE_MIN entfaellt (nicht diskriminativ,
# wall_share bleibt als Metrik berechnet); WALL_NO_PULSE_MAX entfaellt (umgekehrte
# Polaritaet: Metal-Walls PULSIEREN am Beat). Ergebnis 8-Song-Subset: P=0.765 R=0.671
# F1=0.715, Recall je positivem Song 0.47-0.80, FP WALL OF TOZA 7.6% / BFG 10.9%
# (dokumentierte Grenzfaelle, Rest-FP wie D-588). WALL_ENERGY_SHARE_MIN bleibt als Floor
# (0.50 -> 0.05): pos q05 0.061, neg med 0.233 - der alte Wert 0.50 liess keine positiven
# Fenster feuern; als Floor haelt er nur degenerierte (fast energielose) Wand-Baender aus
# der Entscheidung (z. B. Kick-Impulse ohne Content im Wand-Band).
WALL_ENERGY_SHARE_MIN = 0.05  # D-589: wall-band share floor (was 0.50, never fired on real metal)
WALL_FLATNESS_MIN = 0.32  # D-589: noise-like (distorted) wall spectrum in the 500-5000 Hz band
WALL_PULSE_MIN = 0.25  # D-589: onset autocorr at the detected beat lag must EXIST (chug/kick)
WALL_AM_FAST_MIN = 0.05  # D-589: detrended 1-4 kHz band-env autocorr at the beat lag (scream guard)
WALL_PEAK_MIN = 2.0  # D-589: z_peak floor - a distorted-guitar wall carries pitched harmonic
# content (pos q05 2.53); broadband impulsive clicks (synthetic kick trains, z_peak ~1.2)
# are spectrally flat but NOT a wall


def _majority_flags(votes: list) -> list[str]:
    """D-597: strict-majority merge of one block's window measurements - a flag counts
    for the block when it was set in MORE than half of all covering windows (per flag
    independent); a single vote yields exactly its own flags. Mirrors the backend's
    majority_flags (D-570), which merges the per-PLAY measurements."""
    if not votes:
        return []
    half = len(votes) / 2.0
    out = []
    for f in FEATURE_FLAGS:
        if sum(1 for v in votes if f in v) > half:
            out.append(f)
    return sorted(out)


def _mono(samples, channels: int = 2) -> np.ndarray:
    """Downmix interleaved multi-channel samples to a 1-D float64 mono array."""
    arr = np.asarray(samples, dtype=np.float64)
    if arr.size == 0:
        return arr
    ch = int(channels) if channels and channels > 0 else 1
    if ch > 1 and arr.size % ch == 0:
        arr = arr.reshape(-1, ch).mean(axis=1)
    return arr


# D-598: a block whose RMS is below this is silent -> chroma_block returns a zero vector
# WITHOUT calling chroma_stft (an all-zero spectrum makes librosa's pitch_tuning emit
# "Trying to estimate tuning from empty frequency set", librosa/core/pitch.py:104)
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


def detect_song_features(pcm_window, onset_env, sample_rate: int, bpm: float | None = None, return_metrics: bool = False):
    """D-569: song-feature flags of one RING_SEC PCM window - {zaag, triplet_kick,
    reverse_bass, metal_wall}, several flags per window allowed. This is song-FEATURE
    recognition on the recorded audio, not genre classification and not song
    identification; only the flag names are ever transported. D-580: with
    return_metrics=True the call returns (flags, metrics) instead of only flags; the
    metrics dict carries the raw measured values (bpm, pulse, z_flat, z_stat, z_am,
    z_wob, z_sustain, z_peak, z_am_fast, triplet_ac1/ac3/ratio/scan_bpm, bass_share,
    offbeat_ratio, rb_bac_l/rb_bac_half/rb_x0/rb_xhalf/rb_xl/rb_z0/rb_zhalf, wall_share,
    wall_flat) for calibration - default behavior
    (return_metrics=False -> list of flags) is unchanged. Measured on the window:
    - zaag (incl. microwave, D-586 calibrated on the 16-song corpus): dense harmonic stack /
      high spectral flatness in 1-4 kHz, spectral stationarity over the window, AM locked
      to the beat period (60/bpm) incl. the detrended fast envelope (z_am_fast), and a
      sustained (non-impulsive) band envelope; the microwave variant shows FM wobble of
      the dominant 1-4 kHz bin (sustained pure-tone wobble or stationary peaky stack).
    - triplet_kick (D-587, kalibriert am 16-Song-Korpus): at the beat lag L = 60/bpm of the
      DETECTED bpm (evaluated only for bpm in TRIPLET_BPM_MIN..MAX) the onset autocorrelation
      reaches TRIPLET_AC_MIN, the best third-lag max(ac(L/3), ac(2L/3)) reaches
      TRIPLET_AC3_MIN, and the half-lag ac(L/2) stays below TRIPLET_HALF_MAX (3er-Gruppen
      without a competing 8th-note grid).
    - reverse_bass (D-588, kalibriert am 16-Song-Korpus): at 140-170 BPM with a real kick
      pulse and a real bass line, the bass-band envelope pulses once per beat but NOT at
      half-beat (ac(L) - ac(L/2) >= 0.20) and is displaced by half a beat from the onsets
      (xcorr(bass, onset, L/2) - max(xcorr@0, xcorr@L) >= 0.03, xcorr@0 <= -0.05) or from the
      1-4 kHz band content (xcorr(bass, zaag, L/2) - xcorr(bass, zaag, 0) >= 0.25).
    - metal_wall (D-589, kalibriert am 16-Song-Korpus): sustained noise-like (distorted)
      wall spectrum in 500-5000 Hz (wall_flat >= WALL_FLATNESS_MIN) WITH a beat-locked
      pulse at the detected bpm (pulse >= WALL_PULSE_MIN - metal chug/kick pulses on the
      beat) AND beat-locked fast AM of the 1-4 kHz band (z_am_fast >= WALL_AM_FAST_MIN -
      rejects scream/phrase-driven content like BFG Division) AND pitched harmonic content
      (z_peak >= WALL_PEAK_MIN - rejects broadband impulsive clicks, which are flat but
      not a guitar wall).
    """
    flags: list[str] = []
    # D-580: raw metric values of the window (calibration harness); None where not computed
    metrics: dict = {
        "bpm": None, "pulse": None,
        "z_flat": None, "z_stat": None, "z_am": None, "z_wob": None, "z_sustain": None,
        "z_peak": None, "z_am_fast": None,
        "triplet_ac1": None, "triplet_ac3": None, "triplet_ratio": None, "triplet_scan_bpm": None,
        "bass_share": None, "offbeat_ratio": None, "wall_share": None, "wall_flat": None,
        "rb_bac_l": None, "rb_bac_half": None, "rb_x0": None, "rb_xhalf": None, "rb_xl": None,
        "rb_z0": None, "rb_zhalf": None,
    }
    pcm = np.asarray(pcm_window, dtype=np.float64)
    env = np.asarray(onset_env, dtype=np.float64)
    if pcm.size < N_FFT or env.size < 8:
        return (flags, metrics) if return_metrics else flags
    sr = int(sample_rate)
    fs = sr / HOP_LENGTH  # envelope frames per second
    if bpm is None:
        bpm = estimate_bpm_onset(env, sr)
    metrics["bpm"] = float(bpm) if bpm is not None else None
    power = np.abs(librosa.stft(pcm, n_fft=N_FFT, hop_length=HOP_LENGTH)) ** 2
    freqs = librosa.fft_frequencies(sr=sr, n_fft=N_FFT)

    def band(lo: float, hi: float) -> np.ndarray:
        m = (freqs >= lo) & (freqs <= hi)
        return power[m]

    zaag_band = band(*ZAAG_BAND_HZ)
    bass_band = band(*BASS_BAND_HZ)
    wall_band = band(*WALL_BAND_HZ)
    if zaag_band.size == 0 or wall_band.size == 0:
        return (flags, metrics) if return_metrics else flags
    pulse = _env_autocorr_at(env, 60.0 / bpm * fs) if bpm else 0.0
    metrics["pulse"] = pulse
    # --- zaag ---
    z_flat = float(np.mean(_spectral_flatness(zaag_band)))
    z_stat = _consec_corr(zaag_band)
    z_env = zaag_band.sum(axis=0)
    z_sustain = float(z_env.mean() / (z_env.max() + 1e-12))
    z_am = _env_autocorr_at(z_env, 60.0 / bpm * fs) if bpm else 0.0
    z_wob = float(np.std(np.argmax(zaag_band, axis=0)))
    # D-586: peakiness of the mean zaag-band spectrum (pitched harmonic stack vs noise/scream)
    z_spec = zaag_band.mean(axis=1)
    z_peak = float(z_spec.max() / (z_spec.mean() + 1e-12))
    # D-586: beat-locked AM of the FAST band envelope - detrend the ~1 s trend first, so
    # phrase-level envelope movement (screams) does not masquerade as beat lock
    trend_win = max(3, int(round(1.0 * fs)))
    z_detrend = z_env - np.convolve(z_env, np.ones(trend_win) / trend_win, mode="same")
    z_am_fast = _env_autocorr_at(z_detrend, 60.0 / bpm * fs) if bpm else 0.0
    metrics.update(z_flat=z_flat, z_stat=z_stat, z_am=z_am, z_wob=z_wob, z_sustain=z_sustain,
                   z_peak=z_peak, z_am_fast=z_am_fast)
    # D-586 (aendert D-569, kalibriert am 16-Song-Korpus): classic zaag = stationary, dense,
    # beat-locked band with a real pulse; microwave = FM-wobbling dominant bin, either a
    # sustained pure-tone wobble (high sustain + beat-locked fast AM) or a stationary peaky
    # stack (real MICROWAVE). Both branches guard on z_am_fast/z_peak so impulsive screams
    # (BFG Division) do not fire.
    z_base = z_sustain >= ZAAG_SUSTAIN_MIN and pulse >= ZAAG_PULSE_MIN
    z_classic = (
        z_base
        and z_stat >= ZAAG_STATIONARITY_MIN
        and z_flat >= ZAAG_FLATNESS_MIN
        and z_am >= ZAAG_AM_LOCK_MIN
        and z_am_fast >= ZAAG_AM_FAST_MIN
    )
    z_microwave = (
        z_wob >= ZAAG_FM_WOBBLE_MIN
        and pulse >= ZAAG_PULSE_MIN
        and (
            (z_sustain >= ZAAG_MICROWAVE_SUSTAIN_MIN and z_am_fast >= ZAAG_AM_FAST_MIN)
            or (z_stat >= ZAAG_MICROWAVE_STAT_MIN and z_peak >= ZAAG_MICROWAVE_PEAK_MIN and z_sustain >= ZAAG_SUSTAIN_MIN)
        )
    )
    if z_classic or z_microwave:
        flags.append(FEATURE_FLAG_ZAAG)
    # --- triplet_kick: 3er-Gruppen on the beat period ---
    # D-587 (aendert D-569, kalibriert am 16-Song-Korpus): the beat lag L is derived from the
    # DETECTED bpm (only evaluated when it lies in the tekk range TRIPLET_BPM_MIN..MAX), not
    # from an independent 0.5-BPM scan argmax - the scan argmax could lock onto a lag unrelated
    # to the detected tempo (e.g. 200 BPM double-time songs locking at 132 BPM) and produce
    # phantom ac(L/3). Decision: real beat pulse (ac(L) >= TRIPLET_AC_MIN), strong third-lag
    # (max(ac(L/3), ac(2L/3)) >= TRIPLET_AC3_MIN) and NO strong half-lag (ac(L/2) <=
    # TRIPLET_HALF_MAX, rejects straight 8th-note grids).
    if bpm is not None and TRIPLET_BPM_MIN <= bpm <= TRIPLET_BPM_MAX and env.size >= 16:
        ac = _autocorr(env)
        if ac is not None:
            lag = 60.0 / bpm * fs
            ac1 = _interp_ac(ac, lag)
            ac3 = max(_interp_ac(ac, lag / 3.0), _interp_ac(ac, 2.0 * lag / 3.0))
            ac_half = _interp_ac(ac, lag / 2.0)
            metrics["triplet_ac1"] = ac1
            metrics["triplet_ac3"] = ac3
            metrics["triplet_ratio"] = ac3 / max(ac1, 1e-9)
            metrics["triplet_scan_bpm"] = float(bpm)  # D-587: bpm of the lag actually used
            if ac1 >= TRIPLET_AC_MIN and ac3 >= TRIPLET_AC3_MIN and ac_half <= TRIPLET_HALF_MAX:
                flags.append(FEATURE_FLAG_TRIPLET_KICK)
    # --- reverse_bass: bass impulses displaced by half a beat from the kick/onsets ---
    # D-588 (aendert D-569, kalibriert am 16-Song-Korpus): statt der undiskriminativen
    # Offbeat-Mitte (offbeat_ratio, Nenner = mittlere Bass-Energie -> ~1 fuer jedes pulsierende
    # Signal) werden Phasenverschiebungs-Metriken der Bass-Band-Huellkurve gegen die Beat-Lags
    # ausgewertet: bac_L/bac_half (Bass pulsiert 1x pro Beat, nicht 2x), x0/xhalf/xl (Bass vs.
    # Onset-Huelle) und z0/zhalf (Bass vs. 1-4-kHz-Band, fuer onset-dominierte Fenster).
    bass_share = float(bass_band.sum() / (power.sum() + 1e-12))
    metrics["bass_share"] = bass_share
    if bpm is not None:
        b_env = bass_band.sum(axis=0)
        beat_sec = 60.0 / bpm
        frame_sec = 1.0 / fs
        phases = (np.arange(b_env.size) * frame_sec % beat_sec) / beat_sec
        offbeat = (phases >= 0.25) & (phases <= 0.75)
        metrics["offbeat_ratio"] = float(b_env[offbeat].mean() / (b_env.mean() + 1e-12)) if offbeat.any() else 0.0
        lag = 60.0 / bpm * fs
        rb_bac_l = _env_autocorr_at(b_env, lag)
        rb_bac_half = _env_autocorr_at(b_env, lag / 2.0)
        rb_x0 = _xcorr_at(b_env, env, 0.0)
        rb_xhalf = _xcorr_at(b_env, env, lag / 2.0)
        rb_xl = _xcorr_at(b_env, env, lag)
        rb_z0 = _xcorr_at(b_env, z_env, 0.0)
        rb_zhalf = _xcorr_at(b_env, z_env, lag / 2.0)
        metrics.update(rb_bac_l=rb_bac_l, rb_bac_half=rb_bac_half, rb_x0=rb_x0, rb_xhalf=rb_xhalf,
                       rb_xl=rb_xl, rb_z0=rb_z0, rb_zhalf=rb_zhalf)
        if (
            REVERSE_BASS_BPM_MIN <= bpm <= REVERSE_BASS_BPM_MAX
            and pulse >= REVERSE_BASS_PULSE_MIN
            and bass_share >= REVERSE_BASS_SHARE_MIN
            and rb_bac_l - rb_bac_half >= REVERSE_BASS_BDIFF_MIN
            and rb_x0 <= REVERSE_BASS_X0_MAX
            and (
                rb_xhalf - max(rb_x0, rb_xl) >= REVERSE_BASS_XDISP_MIN
                or rb_zhalf - rb_z0 >= REVERSE_BASS_ZDISP_MIN
            )
        ):
            flags.append(FEATURE_FLAG_REVERSE_BASS)
    # --- metal_wall: sustained distorted wall WITH a beat-locked pulse ---
    # D-589 (aendert D-569, kalibriert am 16-Song-Korpus): wall_share is NOT
    # discriminative (pos med 0.198 vs neg med 0.233) and the pulse polarity flips - a real
    # metal wall chugs ON the beat (pos pulse med 0.471), so the wall must come WITH a
    # beat-locked pulse, not without one. Decision: noise-like wall band (flatness) +
    # pulse at the detected beat lag + beat-locked fast AM of the 1-4 kHz band (scream
    # guard, reuses the D-586 z_am_fast metric).
    w_share = float(wall_band.sum() / (power.sum() + 1e-12))
    w_flat = float(np.mean(_spectral_flatness(wall_band)))
    metrics["wall_share"] = w_share
    metrics["wall_flat"] = w_flat
    if (
        w_share >= WALL_ENERGY_SHARE_MIN
        and w_flat >= WALL_FLATNESS_MIN
        and pulse >= WALL_PULSE_MIN
        and z_am_fast >= WALL_AM_FAST_MIN
        and z_peak >= WALL_PEAK_MIN
    ):
        flags.append(FEATURE_FLAG_METAL_WALL)
    return (flags, metrics) if return_metrics else flags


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
