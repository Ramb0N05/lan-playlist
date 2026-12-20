"""Builtin feature detector plugin (PLG-ANF-010): zaag (incl. microwave variant, D-586).
Decision logic + thresholds moved out of the core dispatcher; core keeps the primitives,
the accumulator and the majority voting."""

import numpy as np

# D-569/D-586 calibrated thresholds (config_defaults in plugin.toml mirror these)
ZAAG_FLATNESS_MIN = 0.05
ZAAG_STATIONARITY_MIN = 0.90
ZAAG_AM_LOCK_MIN = 0.35
ZAAG_AM_FAST_MIN = 0.17
ZAAG_PULSE_MIN = 0.20
ZAAG_SUSTAIN_MIN = 0.10
ZAAG_FM_WOBBLE_MIN = 20.0
ZAAG_MICROWAVE_SUSTAIN_MIN = 0.50
ZAAG_MICROWAVE_STAT_MIN = 0.93
ZAAG_MICROWAVE_PEAK_MIN = 8.0

FLAG = "zaag"


def detect(pcm_window, onset_env, sample_rate, bpm, api):
    """Detector contract (PLG-ANF-004): return the flags this window matches."""
    cfg = api.get_config()
    zaag_band = api.zaag_band
    env = api.env
    fs = api.fs
    pulse = api.pulse
    z_flat = float(np.mean(api.spectral_flatness(zaag_band)))
    z_stat = api.consec_corr(zaag_band)
    z_env = zaag_band.sum(axis=0)
    z_sustain = float(z_env.mean() / (z_env.max() + 1e-12))
    z_am = api.env_autocorr_at(z_env, 60.0 / bpm * fs) if bpm else 0.0
    z_wob = float(np.std(np.argmax(zaag_band, axis=0)))
    z_spec = zaag_band.mean(axis=1)
    z_peak = float(z_spec.max() / (z_spec.mean() + 1e-12))
    trend_win = max(3, int(round(1.0 * fs)))
    z_detrend = z_env - np.convolve(z_env, np.ones(trend_win) / trend_win, mode="same")
    z_am_fast = api.env_autocorr_at(z_detrend, 60.0 / bpm * fs) if bpm else 0.0
    api.note_metrics({"z_flat": z_flat, "z_stat": z_stat, "z_am": z_am, "z_wob": z_wob,
                      "z_sustain": z_sustain, "z_peak": z_peak, "z_am_fast": z_am_fast})
    z_base = z_sustain >= cfg["ZAAG_SUSTAIN_MIN"] and pulse >= cfg["ZAAG_PULSE_MIN"]
    z_classic = (
        z_base
        and z_stat >= cfg["ZAAG_STATIONARITY_MIN"]
        and z_flat >= cfg["ZAAG_FLATNESS_MIN"]
        and z_am >= cfg["ZAAG_AM_LOCK_MIN"]
        and z_am_fast >= cfg["ZAAG_AM_FAST_MIN"]
    )
    z_microwave = (
        z_wob >= cfg["ZAAG_FM_WOBBLE_MIN"]
        and pulse >= cfg["ZAAG_PULSE_MIN"]
        and (
            (z_sustain >= cfg["ZAAG_MICROWAVE_SUSTAIN_MIN"] and z_am_fast >= cfg["ZAAG_AM_FAST_MIN"])
            or (z_stat >= cfg["ZAAG_MICROWAVE_STAT_MIN"] and z_peak >= cfg["ZAAG_MICROWAVE_PEAK_MIN"] and z_sustain >= cfg["ZAAG_SUSTAIN_MIN"])
        )
    )
    return [FLAG] if (z_classic or z_microwave) else []


def register(registry):
    from daemon.analysis import api as _api

    _api.register_detector("feature-detector-zaag", detect)
