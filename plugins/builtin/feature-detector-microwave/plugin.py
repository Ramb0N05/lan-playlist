"""Builtin feature detector plugin (PLG-ANF-013): microwave (FM-wobbling dominant
bin in the zaag band, e.g. a microwave oven - D-586 branch, extracted from the zaag
plugin). Decision logic + thresholds live here; core keeps the primitives, the
accumulator and the majority voting."""

import numpy as np

# D-586 calibrated thresholds (config_defaults in plugin.toml mirror these)
MICROWAVE_WOBBLE_MIN = 20.0
MICROWAVE_PULSE_MIN = 0.20
MICROWAVE_SUSTAIN_MIN = 0.10
MICROWAVE_FAST_SUSTAIN_MIN = 0.50
MICROWAVE_AM_FAST_MIN = 0.17
MICROWAVE_STAT_MIN = 0.93
MICROWAVE_PEAK_MIN = 8.0

FLAG = "microwave"


def detect(pcm_window, onset_env, sample_rate, bpm, api):
    """Detector contract (PLG-ANF-004): return the flags this window matches."""
    cfg = api.get_config()
    zaag_band = api.zaag_band
    env = api.env
    fs = api.fs
    pulse = api.pulse
    z_stat = api.consec_corr(zaag_band)
    z_env = zaag_band.sum(axis=0)
    z_sustain = float(z_env.mean() / (z_env.max() + 1e-12))
    z_wob = float(np.std(np.argmax(zaag_band, axis=0)))
    z_spec = zaag_band.mean(axis=1)
    z_peak = float(z_spec.max() / (z_spec.mean() + 1e-12))
    trend_win = max(3, int(round(1.0 * fs)))
    z_detrend = z_env - np.convolve(z_env, np.ones(trend_win) / trend_win, mode="same")
    z_am_fast = api.env_autocorr_at(z_detrend, 60.0 / bpm * fs) if bpm else 0.0
    api.note_metrics({"mw_wob": z_wob, "mw_sustain": z_sustain, "mw_stat": z_stat,
                      "mw_peak": z_peak, "mw_am_fast": z_am_fast})
    if (
        z_wob >= cfg["MICROWAVE_WOBBLE_MIN"]
        and pulse >= cfg["MICROWAVE_PULSE_MIN"]
        and (
            (z_sustain >= cfg["MICROWAVE_FAST_SUSTAIN_MIN"] and z_am_fast >= cfg["MICROWAVE_AM_FAST_MIN"])
            or (z_stat >= cfg["MICROWAVE_STAT_MIN"] and z_peak >= cfg["MICROWAVE_PEAK_MIN"] and z_sustain >= cfg["MICROWAVE_SUSTAIN_MIN"])
        )
    ):
        return [FLAG]
    return []


def register(registry):
    from daemon.analysis import api as _api

    _api.register_detector("feature-detector-microwave", detect)
