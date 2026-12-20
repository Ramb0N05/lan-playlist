"""Builtin feature detector plugin (PLG-ANF-010): reverse_bass (D-588, bass impulses
displaced by half a beat from the kick/onsets). Decision logic + thresholds moved out of
the core dispatcher."""

import numpy as np

FLAG = "reverse_bass"

REVERSE_BASS_BDIFF_MIN = 0.20
REVERSE_BASS_X0_MAX = 0.0
REVERSE_BASS_XDISP_MIN = 0.03
REVERSE_BASS_ZDISP_MIN = 0.25
REVERSE_BASS_SHARE_MIN = 0.05
REVERSE_BASS_BPM_MIN = 140.0
REVERSE_BASS_BPM_MAX = 170.0
REVERSE_BASS_PULSE_MIN = 0.30


def detect(pcm_window, onset_env, sample_rate, bpm, api):
    cfg = api.get_config()
    env = api.env
    fs = api.fs
    bass_band = api.bass_band
    pulse = api.pulse
    bass_share = float(bass_band.sum() / (api.power.sum() + 1e-12))
    api.note_metrics({"bass_share": bass_share})
    if bpm is None:
        return []
    b_env = bass_band.sum(axis=0)
    beat_sec = 60.0 / bpm
    frame_sec = 1.0 / fs
    phases = (np.arange(b_env.size) * frame_sec % beat_sec) / beat_sec
    offbeat = (phases >= 0.25) & (phases <= 0.75)
    api.note_metrics({"offbeat_ratio": float(b_env[offbeat].mean() / (b_env.mean() + 1e-12)) if offbeat.any() else 0.0})
    lag = 60.0 / bpm * fs
    z_env = api.zaag_band.sum(axis=0)
    rb_bac_l = api.env_autocorr_at(b_env, lag)
    rb_bac_half = api.env_autocorr_at(b_env, lag / 2.0)
    rb_x0 = api.xcorr_at(b_env, env, 0.0)
    rb_xhalf = api.xcorr_at(b_env, env, lag / 2.0)
    rb_xl = api.xcorr_at(b_env, env, lag)
    rb_z0 = api.xcorr_at(b_env, z_env, 0.0)
    rb_zhalf = api.xcorr_at(b_env, z_env, lag / 2.0)
    api.note_metrics({"rb_bac_l": rb_bac_l, "rb_bac_half": rb_bac_half, "rb_x0": rb_x0,
                      "rb_xhalf": rb_xhalf, "rb_xl": rb_xl, "rb_z0": rb_z0, "rb_zhalf": rb_zhalf})
    if (
        cfg["REVERSE_BASS_BPM_MIN"] <= bpm <= cfg["REVERSE_BASS_BPM_MAX"]
        and pulse >= cfg["REVERSE_BASS_PULSE_MIN"]
        and bass_share >= cfg["REVERSE_BASS_SHARE_MIN"]
        and rb_bac_l - rb_bac_half >= cfg["REVERSE_BASS_BDIFF_MIN"]
        and rb_x0 <= cfg["REVERSE_BASS_X0_MAX"]
        and (
            rb_xhalf - max(rb_x0, rb_xl) >= cfg["REVERSE_BASS_XDISP_MIN"]
            or rb_zhalf - rb_z0 >= cfg["REVERSE_BASS_ZDISP_MIN"]
        )
    ):
        return [FLAG]
    return []


def register(registry):
    from daemon.analysis import api as _api

    _api.register_detector("feature-detector-reverse-bass", detect)
