"""Builtin feature detector plugin (PLG-ANF-010): metal_wall (D-589, sustained
distorted wall WITH a beat-locked pulse). Decision logic + thresholds moved out of the
core dispatcher."""

import numpy as np

FLAG = "metal_wall"

WALL_ENERGY_SHARE_MIN = 0.05
WALL_FLATNESS_MIN = 0.32
WALL_PULSE_MIN = 0.25
WALL_AM_FAST_MIN = 0.05
WALL_PEAK_MIN = 2.0


def detect(pcm_window, onset_env, sample_rate, bpm, api):
    cfg = api.get_config()
    wall_band = api.wall_band
    fs = api.fs
    pulse = api.pulse
    w_share = float(wall_band.sum() / (api.power.sum() + 1e-12))
    w_flat = float(np.mean(api.spectral_flatness(wall_band)))
    api.note_metrics({"wall_share": w_share, "wall_flat": w_flat})
    # scream guard + pitched-content floor: fast AM and peakiness of the 1-4 kHz band
    zaag_band = api.zaag_band
    z_env = zaag_band.sum(axis=0)
    z_spec = zaag_band.mean(axis=1)
    z_peak = float(z_spec.max() / (z_spec.mean() + 1e-12))
    trend_win = max(3, int(round(1.0 * fs)))
    z_detrend = z_env - np.convolve(z_env, np.ones(trend_win) / trend_win, mode="same")
    z_am_fast = api.env_autocorr_at(z_detrend, 60.0 / bpm * fs) if bpm else 0.0
    if (
        w_share >= cfg["WALL_ENERGY_SHARE_MIN"]
        and w_flat >= cfg["WALL_FLATNESS_MIN"]
        and pulse >= cfg["WALL_PULSE_MIN"]
        and z_am_fast >= cfg["WALL_AM_FAST_MIN"]
        and z_peak >= cfg["WALL_PEAK_MIN"]
    ):
        return [FLAG]
    return []


def register(registry):
    from daemon.analysis import api as _api

    _api.register_detector("feature-detector-metal-wall", detect)
