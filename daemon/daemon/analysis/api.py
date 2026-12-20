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

import logging
import math
import pathlib
import threading
from collections import deque

import librosa
import numpy as np

from .primitives import *  # sibling (split module)
from .key_bpm import *  # sibling (split module)
from .primitives import _spectral_flatness  # cross-ref (split fix)
from .primitives import _consec_corr  # cross-ref (split fix)
from .primitives import _env_autocorr_at  # cross-ref (split fix)
from .primitives import _autocorr  # cross-ref (split fix)
from .primitives import _interp_ac  # cross-ref (split fix)
from .primitives import _xcorr_at  # cross-ref (split fix)
from .primitives import _mono  # cross-ref (split fix)
from .primitives import _pearson  # cross-ref (split fix)
from .primitives import _rms_ok  # cross-ref (split fix)

FEATURE_FLAG_ZAAG = "zaag"


FEATURE_FLAG_TRIPLET_KICK = "triplet_kick"


FEATURE_FLAG_REVERSE_BASS = "reverse_bass"


FEATURE_FLAG_METAL_WALL = "metal_wall"


FEATURE_FLAG_MICROWAVE = "microwave"


# PLG-ANF-013: fallback list for old daemons/clients; the live merge is the union of
# the flags actually voted (see _majority_flags)
FEATURE_FLAGS = (FEATURE_FLAG_ZAAG, FEATURE_FLAG_TRIPLET_KICK, FEATURE_FLAG_REVERSE_BASS, FEATURE_FLAG_METAL_WALL)


FEATURE_STRIDE_BLOCKS = max(1, int(round(RING_SEC / 2.0)))  # D-569: 5 at RING_SEC = 10


FEATURE_MIN_WINDOW_SEC = 2.0  # D-569: below this window length no feature detection runs


ZAAG_BAND_HZ = (1000.0, 4000.0)  # D-569: zaag distortion-density band (~1-4 kHz)


BASS_BAND_HZ = (20.0, 160.0)  # D-569: bass/offbeat-bass band


WALL_BAND_HZ = (500.0, 5000.0)  # D-569: distorted guitar wall band


ZAAG_FLATNESS_MIN = 0.05  # D-569: spectral flatness of the zaag band (dense harmonic stack)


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


TRIPLET_AC_MIN = 0.45  # D-587 (was 0.40): autocorr strength at the detected beat lag L (corpus: pos q25 0.38 / neg q95 0.72 overlap, 0.45 sits in the gap with margin)


TRIPLET_AC3_MIN = 0.15  # D-587 (ersetzt TRIPLET_RATIO_MIN=0.50): autocorr at the best third-lag


TRIPLET_HALF_MAX = 0.10  # D-587: ac(L/2) must stay low - a true 3-per-beat grid has no strong


REVERSE_BASS_BDIFF_MIN = 0.20  # D-588: ac_bass(L) - ac_bass(L/2) - Bass pulsiert 1x pro Beat


REVERSE_BASS_X0_MAX = 0.0  # D-588: bass-onset cross-corr at lag 0 must stay non-positive (not on-beat)


REVERSE_BASS_XDISP_MIN = 0.03  # D-588: xcorr(bass, onset, L/2) - max(xcorr@0, xcorr@L)


REVERSE_BASS_ZDISP_MIN = 0.25  # D-588: xcorr(bass, zaag-band, L/2) - xcorr(bass, zaag-band, 0)


REVERSE_BASS_SHARE_MIN = 0.05  # D-569: bass-band share of the total energy (a real bass line)


REVERSE_BASS_BPM_MIN = 140.0  # D-569: characteristic range 150-160 BPM


REVERSE_BASS_BPM_MAX = 170.0


REVERSE_BASS_PULSE_MIN = 0.30  # D-569: a kick pulse must exist at all


WALL_ENERGY_SHARE_MIN = 0.05  # D-589: wall-band share floor (was 0.50, never fired on real metal)


WALL_FLATNESS_MIN = 0.32  # D-589: noise-like (distorted) wall spectrum in the 500-5000 Hz band


WALL_PULSE_MIN = 0.25  # D-589: onset autocorr at the detected beat lag must EXIST (chug/kick)


WALL_AM_FAST_MIN = 0.05  # D-589: detrended 1-4 kHz band-env autocorr at the beat lag (scream guard)


WALL_PEAK_MIN = 2.0  # D-589: z_peak floor - a distorted-guitar wall carries pitched harmonic


def _majority_flags(votes: list) -> list[str]:
    """D-597 + PLG-ANF-013: strict-majority merge of one block's window measurements - a
    flag counts for the block when it was set in MORE than half of all covering windows
    (per flag independent); a single vote yields exactly its own flags. The flag set is
    the UNION of all flags present in the votes (FEATURE_FLAGS stays as the fallback
    export for old clients), so plugin flags like "microwave" merge too. Mirrors the
    backend's majority_flags (D-570), which merges the per-PLAY measurements."""
    if not votes:
        return []
    half = len(votes) / 2.0
    union = {f for v in votes for f in v}
    out = []
    for f in union:
        if sum(1 for v in votes if f in v) > half:
            out.append(f)
    return sorted(out)



_CONFIG_DEFAULTS = {
    'ZAAG_FLATNESS_MIN': 0.05,
    'ZAAG_STATIONARITY_MIN': 0.90,
    'ZAAG_AM_LOCK_MIN': 0.35,
    'ZAAG_AM_FAST_MIN': 0.17,
    'ZAAG_PULSE_MIN': 0.20,
    'ZAAG_SUSTAIN_MIN': 0.10,
    'ZAAG_FM_WOBBLE_MIN': 20.0,
    'ZAAG_MICROWAVE_SUSTAIN_MIN': 0.50,
    'ZAAG_MICROWAVE_STAT_MIN': 0.93,
    'ZAAG_MICROWAVE_PEAK_MIN': 8.0,
    'MICROWAVE_WOBBLE_MIN': 20.0,
    'MICROWAVE_PULSE_MIN': 0.20,
    'MICROWAVE_SUSTAIN_MIN': 0.10,
    'MICROWAVE_FAST_SUSTAIN_MIN': 0.50,
    'MICROWAVE_AM_FAST_MIN': 0.17,
    'MICROWAVE_STAT_MIN': 0.93,
    'MICROWAVE_PEAK_MIN': 8.0,
    'TRIPLET_BPM_MIN': 120.0,
    'TRIPLET_BPM_MAX': 190.0,
    'TRIPLET_AC_MIN': 0.45,
    'TRIPLET_AC3_MIN': 0.15,
    'TRIPLET_HALF_MAX': 0.10,
    'REVERSE_BASS_BDIFF_MIN': 0.20,
    'REVERSE_BASS_X0_MAX': 0.0,
    'REVERSE_BASS_XDISP_MIN': 0.03,
    'REVERSE_BASS_ZDISP_MIN': 0.25,
    'REVERSE_BASS_SHARE_MIN': 0.05,
    'REVERSE_BASS_BPM_MIN': 140.0,
    'REVERSE_BASS_BPM_MAX': 170.0,
    'REVERSE_BASS_PULSE_MIN': 0.30,
    'WALL_ENERGY_SHARE_MIN': 0.05,
    'WALL_FLATNESS_MIN': 0.32,
    'WALL_PULSE_MIN': 0.25,
    'WALL_AM_FAST_MIN': 0.05,
    'WALL_PEAK_MIN': 2.0,
}

# --- PLG-ANF-004 / PLG-ANF-010: detector registry + dispatcher -----------------
# The four core detectors ship as builtin plugins under plugins/builtin/feature-detector-*
# and register themselves here via register(); plugins loaded from plugins_dir replace
# them (same plugin id). detect_song_features stays the public entry point.

_DETECTORS: list = []  # [(plugin_id, detect_fn)]
_DETECTOR_LOCK = threading.Lock()
_BUILTINS_LOADED = False
# PLG-ANF-013: builtin manifests parsed during _load_builtin_detectors (plugin_id ->
# {config_defaults, ui}); the plugin host registers the state-aware providers below
_BUILTIN_MANIFESTS: dict = {}
_PLUGIN_CONFIG_PROVIDER = None  # callable(plugin_id) -> dict | None
_BUILTIN_ENABLED_PROVIDER = None  # callable(plugin_id) -> bool


def set_plugin_config_provider(fn) -> None:
    """PLG-ANF-013: register callable(plugin_id) -> merged config dict (manifest
    config_defaults overridden by the daemon state.json config)."""
    global _PLUGIN_CONFIG_PROVIDER
    _PLUGIN_CONFIG_PROVIDER = fn


def set_builtin_enabled_provider(fn) -> None:
    """PLG-ANF-013: register callable(plugin_id) -> bool; a builtin detector marked
    enabled=false in the daemon state.json is not registered."""
    global _BUILTIN_ENABLED_PROVIDER
    _BUILTIN_ENABLED_PROVIDER = fn


def builtin_manifests() -> dict:
    _load_builtin_detectors()
    return dict(_BUILTIN_MANIFESTS)


def register_detector(plugin_id: str, fn) -> None:
    """PLG-ANF-004: register a feature detector; same plugin_id replaces the old one."""
    with _DETECTOR_LOCK:
        _DETECTORS[:] = [(pid, f) for pid, f in _DETECTORS if pid != plugin_id]
        _DETECTORS.append((plugin_id, fn))


def detectors() -> list:
    _load_builtin_detectors()
    return list(_DETECTORS)


def _builtin_base_dirs():
    here = pathlib.Path(__file__).resolve()
    return [here.parents[3] / "plugins" / "builtin", here.parents[2] / "plugins" / "builtin"]


def _load_builtin_detectors() -> None:
    """Load the builtin detector plugins from the repo's plugins/builtin dir (PLG-10,
    PLG-ANF-013: also parses each plugin.toml; a builtin disabled in the daemon
    state.json is not registered)."""
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    import importlib.util
    import tomllib

    for base in _builtin_base_dirs():
        if not base.is_dir():
            continue
        for pkg_dir in sorted(base.glob("feature-detector-*")):
            entry = pkg_dir / "plugin.py"
            manifest = pkg_dir / "plugin.toml"
            if not entry.is_file():
                continue
            plugin_id = pkg_dir.name
            try:
                if manifest.is_file():
                    data = tomllib.loads(manifest.read_text(encoding="utf-8"))
                    plugin_id = data.get("plugin", {}).get("id", pkg_dir.name)
                    _BUILTIN_MANIFESTS[plugin_id] = {
                        "config_defaults": data.get("config_defaults", {}),
                        "ui": data.get("ui", {}),
                        "path": str(pkg_dir),
                    }
            except Exception:
                logging.getLogger(__name__).exception("builtin manifest %s failed to parse", pkg_dir.name)
            if _BUILTIN_ENABLED_PROVIDER is not None:
                try:
                    if not _BUILTIN_ENABLED_PROVIDER(plugin_id):
                        continue
                except Exception:
                    logging.getLogger(__name__).exception("builtin enabled check failed for %s", plugin_id)
            try:
                spec = importlib.util.spec_from_file_location(f"lan_playlist_builtin_{pkg_dir.name}".replace("-", "_"), entry)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                register = getattr(module, "register", None)
                if callable(register):
                    register(None)  # register against the module-level registry
            except Exception:
                logging.getLogger(__name__).exception("builtin detector %s failed to load", pkg_dir.name)


class AnalysisApi:
    """PLG-ANF-004: plugin-facing analysis API (internal to the daemon process, DEC-3).
    Exposes the DSP primitives, the shared per-window context (power spectrum, bands,
    beat pulse) and the metrics accumulator for calibration (D-580)."""

    def __init__(self, pcm, env, sr, fs, bpm, power, freqs):
        self.pcm = pcm
        self.env = env
        self.sample_rate = sr
        self.fs = fs
        self.bpm = bpm
        self.power = power
        self.freqs = freqs
        self.pulse = None
        self.metrics: dict = {}
        self._bands: dict = {}
        self._current_plugin_id: str | None = None  # PLG-ANF-013: set by detect_window

    def note_metrics(self, d: dict) -> None:
        self.metrics.update(d)

    def band(self, lo: float, hi: float):
        key = (lo, hi)
        if key not in self._bands:
            m = (self.freqs >= lo) & (self.freqs <= hi)
            self._bands[key] = self.power[m]
        return self._bands[key]

    def band_envelope(self, lo: float, hi: float):
        return self.band(lo, hi).sum(axis=0)

    def get_config(self, plugin_id: str | None = None) -> dict:
        """PLG-ANF-013: merged config of the calling detector - manifest
        config_defaults overridden by the daemon state.json config via the registered
        provider; without a provider (old callers/tests) the global defaults."""
        pid = plugin_id or self._current_plugin_id
        if pid and _PLUGIN_CONFIG_PROVIDER is not None:
            try:
                cfg = _PLUGIN_CONFIG_PROVIDER(pid)
            except Exception:
                logging.getLogger(__name__).exception("plugin config provider failed for %s", pid)
                cfg = None
            if cfg is not None:
                return cfg
        return _CONFIG_DEFAULTS

    # primitive re-exports (PLG-ANF-004)
    mono = staticmethod(_mono)
    spectral_flatness = staticmethod(_spectral_flatness)
    consec_corr = staticmethod(_consec_corr)
    env_autocorr_at = staticmethod(_env_autocorr_at)
    xcorr_at = staticmethod(_xcorr_at)
    autocorr = staticmethod(_autocorr)
    interp_ac = staticmethod(_interp_ac)
    pearson = staticmethod(_pearson)
    rms = staticmethod(_rms_ok)
    estimate_bpm_onset = staticmethod(estimate_bpm_onset)
    estimate_key = staticmethod(estimate_key)


def detect_window(pcm_window, onset_env, sample_rate: int, bpm: float | None = None, return_metrics: bool = False):
    """PLG-ANF-004/010: dispatcher - computes the shared window context once, then calls
    every registered detector isolated (try/except + per-detector timeout guard is applied
    by the caller in capture; errors are logged and skipped, RSK-2). Collects the flag
    union and the aggregated calibration metrics."""
    flags: list[str] = []
    metrics: dict = {
        "bpm": None, "pulse": None,
        "z_flat": None, "z_stat": None, "z_am": None, "z_wob": None, "z_sustain": None,
        "z_peak": None, "z_am_fast": None,
        "mw_wob": None, "mw_sustain": None, "mw_stat": None, "mw_peak": None, "mw_am_fast": None,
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
    fs = sr / HOP_LENGTH
    if bpm is None:
        bpm = estimate_bpm_onset(env, sr)
    metrics["bpm"] = float(bpm) if bpm is not None else None
    power = np.abs(librosa.stft(pcm, n_fft=N_FFT, hop_length=HOP_LENGTH)) ** 2
    freqs = librosa.fft_frequencies(sr=sr, n_fft=N_FFT)
    api = AnalysisApi(pcm, env, sr, fs, bpm, power, freqs)
    api.pulse = _env_autocorr_at(env, 60.0 / bpm * fs) if bpm else 0.0
    metrics["pulse"] = api.pulse
    api.zaag_band = api.band(*ZAAG_BAND_HZ)
    api.bass_band = api.band(*BASS_BAND_HZ)
    api.wall_band = api.band(*WALL_BAND_HZ)
    if api.zaag_band.size == 0 or api.wall_band.size == 0:
        return (flags, metrics) if return_metrics else flags

    for pid, det in detectors():
        try:
            api._current_plugin_id = pid  # PLG-ANF-013: per-detector config context
            res = det(pcm, env, sr, bpm, api)
            if isinstance(res, (list, tuple, set)):
                for f in res:
                    if isinstance(f, str) and f not in flags:
                        flags.append(f)
        except Exception:
            logging.getLogger(__name__).exception("detector %s failed (skipped, RSK-2)", pid)
        finally:
            api._current_plugin_id = None
    metrics.update(api.metrics)
    return (flags, metrics) if return_metrics else flags


def detect_song_features(pcm_window, onset_env, sample_rate: int, bpm: float | None = None, return_metrics: bool = False):
    """D-569/PLG-ANF-004: song-feature flags of one RING_SEC PCM window - dispatched to the
    registered detectors (builtin: zaag, triplet_kick, reverse_bass, metal_wall); several
    flags per window allowed. Song-FEATURE recognition, not genre classification; only the
    flag names are ever transported. return_metrics=True returns (flags, metrics) for
    calibration (D-580)."""
    return detect_window(pcm_window, onset_env, sample_rate, bpm=bpm, return_metrics=return_metrics)




