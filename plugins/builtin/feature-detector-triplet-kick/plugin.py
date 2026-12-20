"""Builtin feature detector plugin (PLG-ANF-010): triplet_kick (D-587, 3er-Gruppen on
the detected beat period). Decision logic + thresholds moved out of the core dispatcher."""

FLAG = "triplet_kick"

TRIPLET_BPM_MIN = 120.0
TRIPLET_BPM_MAX = 190.0
TRIPLET_AC_MIN = 0.45
TRIPLET_AC3_MIN = 0.15
TRIPLET_HALF_MAX = 0.10


def detect(pcm_window, onset_env, sample_rate, bpm, api):
    cfg = api.get_config()
    env = api.env
    fs = api.fs
    if bpm is not None and cfg["TRIPLET_BPM_MIN"] <= bpm <= cfg["TRIPLET_BPM_MAX"] and env.size >= 16:
        ac = api.autocorr(env)
        if ac is not None:
            lag = 60.0 / bpm * fs
            ac1 = api.interp_ac(ac, lag)
            ac3 = max(api.interp_ac(ac, lag / 3.0), api.interp_ac(ac, 2.0 * lag / 3.0))
            ac_half = api.interp_ac(ac, lag / 2.0)
            api.note_metrics({"triplet_ac1": ac1, "triplet_ac3": ac3,
                              "triplet_ratio": ac3 / max(ac1, 1e-9), "triplet_scan_bpm": float(bpm)})
            if ac1 >= cfg["TRIPLET_AC_MIN"] and ac3 >= cfg["TRIPLET_AC3_MIN"] and ac_half <= cfg["TRIPLET_HALF_MAX"]:
                return [FLAG]
    return []


def register(registry):
    from daemon.analysis import api as _api

    _api.register_detector("feature-detector-triplet-kick", detect)
