"""D-519 tests: evaluated key/BPM analysis of the loopback PCM (daemon/analysis.py).

Synthetic PCM only - no audio device, no real Spotify API (S-03). The daemon never
transports PCM or spectral data, only the evaluated track_key/track_mode/bpm values;
that is asserted at the heartbeat payload level.
"""

from __future__ import annotations

import numpy as np
import pytest

from daemon.analysis import (
    MIN_ANALYSIS_SEC,
    analyze_window,
    chroma_profile,
    estimate_bpm,
    estimate_key,
)
from daemon.capture import WaveformCapture
from daemon.heartbeat import build_payload

SR = 44100


def _sine(freq: float, dur: float, amp: float = 0.4) -> np.ndarray:
    t = np.arange(int(SR * dur)) / SR
    return amp * np.sin(2 * np.pi * freq * t)


def _click_train(bpm: float, dur: float, amp: float = 0.8, click: int = 200) -> np.ndarray:
    """Click train with a known tempo - one short pulse every 60000/bpm ms."""
    n = int(SR * dur)
    out = np.zeros(n)
    pos = np.arange(n) % int(SR * 60.0 / bpm)
    out[pos < click] = amp
    return out


# --- key detection: chroma vs Krumhansl-Schmuckler profiles ---


def test_key_c_major_chord_is_c_major():
    # C4 + E4 + G4 -> key 0 (C), mode 1 (major)
    chord = _sine(261.63, MIN_ANALYSIS_SEC + 2) + _sine(329.63, MIN_ANALYSIS_SEC + 2) + _sine(392.0, MIN_ANALYSIS_SEC + 2)
    res = analyze_window(chord, SR, channels=1)
    assert res["track_key"] == 0 and res["track_mode"] == 1


def test_key_a_minor_chord_is_a_minor():
    # A3 + C4 + E4 -> key 9 (A), mode 0 (minor)
    chord = _sine(220.0, MIN_ANALYSIS_SEC + 2) + _sine(261.63, MIN_ANALYSIS_SEC + 2) + _sine(329.63, MIN_ANALYSIS_SEC + 2)
    res = analyze_window(chord, SR, channels=1)
    assert res["track_key"] == 9 and res["track_mode"] == 0


def test_key_g_major_chord_is_g_major():
    # G3 + B3 + D4 -> key 7 (G), mode 1 (major)
    chord = _sine(196.0, MIN_ANALYSIS_SEC + 2) + _sine(246.94, MIN_ANALYSIS_SEC + 2) + _sine(293.66, MIN_ANALYSIS_SEC + 2)
    res = analyze_window(chord, SR, channels=1)
    assert res["track_key"] == 7 and res["track_mode"] == 1


def test_chroma_and_key_helpers_reject_degenerate_input():
    assert estimate_key(np.zeros(12)) is None
    assert estimate_key(np.ones(12)) is None  # flat -> no tonal content
    assert chroma_profile(np.zeros(0), SR).sum() == 0.0


# --- BPM detection: onset envelope + autocorrelation on the PCM ---


@pytest.mark.parametrize("bpm", [90, 100, 120, 150])
def test_bpm_click_train_within_3_bpm(bpm):
    res = analyze_window(_click_train(bpm, MIN_ANALYSIS_SEC + 2), SR, channels=1)
    assert res["bpm"] is not None and abs(res["bpm"] - bpm) <= 3, (bpm, res["bpm"])


def test_bpm_no_octave_doubling_84():
    res = analyze_window(_click_train(84, MIN_ANALYSIS_SEC + 2), SR, channels=1)
    assert res["bpm"] is not None and abs(res["bpm"] - 84) <= 3 and abs(res["bpm"] - 168) > 3


# --- gating: too short / silent -> no values ---


def test_silent_and_short_windows_yield_no_values():
    assert analyze_window(np.zeros(int(SR * (MIN_ANALYSIS_SEC + 2))), SR, channels=1) == {
        "track_key": None, "track_mode": None, "bpm": None,
    }
    short = analyze_window(_sine(440.0, 2.0), SR, channels=1)
    assert short == {"track_key": None, "track_mode": None, "bpm": None}
    assert analyze_window(_sine(440.0, MIN_ANALYSIS_SEC + 1), SR, channels=1, min_sec=MIN_ANALYSIS_SEC + 5)[
        "track_key"] is None


def test_estimate_bpm_rejects_flat_signal():
    assert estimate_bpm(np.full(SR * 12, 0.3), SR) is None  # constant -> no onsets


# --- capture integration: rolling window feeds the evaluated analysis ---


class _InstantStream:
    """Fake loopback stream: read returns immediately (no real-time pacing)."""

    channels = 2

    def __init__(self, pcm_mono: np.ndarray):
        self._pcm = pcm_mono
        self._pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, frames: int):
        chunk = self._pcm[self._pos : self._pos + frames]
        self._pos += frames
        if chunk.size < frames:
            chunk = np.pad(chunk, (0, frames - chunk.size))
        stereo = np.repeat(chunk, 2)  # upmix mono -> stereo
        return stereo.tolist(), False


def test_capture_analysis_feeds_rolling_window_and_reports_values():
    # small analysis window for the test (min 0.5 s, interval 0.2 s, window 2 s)
    cap = WaveformCapture(
        control=None,
        analysis_window_sec=2.0,
        analysis_min_sec=0.5,
        analysis_interval_sec=0.2,
    )
    chord = _sine(261.63, 3.0) + _sine(329.63, 3.0) + _sine(392.0, 3.0)  # C major
    cap._open_stream = lambda: _InstantStream(chord)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "x"})
    cap.set_anchor(0.0, cap._monotonic())
    cap.ensure_started()
    import time as _time

    deadline = _time.time() + 10
    while _time.time() < deadline:
        a = cap.analysis()
        if a["track_key"] is not None:
            break
        _time.sleep(0.05)
    a = cap.analysis()
    assert a["track_key"] == 0 and a["track_mode"] == 1
    # reset on track change clears the evaluated values
    cap.reset_analysis()
    assert cap.analysis() == {"track_key": None, "track_mode": None, "bpm": None}


# --- heartbeat transport: only the evaluated values, never PCM/spectra ---


def test_build_payload_carries_only_evaluated_analysis_values():
    class _Cfg:
        listener_port = 9753

    class _Control:
        def get_state(self):
            return {"playing": True, "title": "t", "artist": "a", "position_ms": 100}

    payload = build_payload(
        _Cfg(), _Control(), None, "running", False,
        analysis={"track_key": 9, "track_mode": 0, "bpm": 123.4},
    )
    assert payload["track_key"] == 9 and payload["track_mode"] == 0 and payload["bpm"] == 123.4
    # no PCM/spectral field exists at all
    assert not any(k in payload for k in ("pcm", "spectrum", "chroma", "samples", "analysis"))
    # partial analysis: only the present values are transported
    payload = build_payload(_Cfg(), _Control(), None, "running", False, analysis={"track_key": None, "track_mode": None, "bpm": 100.0})
    assert "track_key" not in payload and "track_mode" not in payload and payload["bpm"] == 100.0
    # no analysis -> no fields
    payload = build_payload(_Cfg(), _Control(), None, "running", False, analysis=None)
    assert "track_key" not in payload and "bpm" not in payload


# --- D-521: latency measurement transport (position_ts + rtt/offset from server_time) ---


def test_d521_heartbeat_carries_position_ts_and_previous_beat_rtt_offset():
    import asyncio
    import time
    from datetime import datetime, timezone

    from daemon.heartbeat import heartbeat_loop

    class Cfg:
        app_url = "http://x"
        device_token = "t"
        listener_port = 9753
        heartbeat_interval_sec = 0.05

    class Ctrl:
        def get_state(self):
            return {"playing": True, "title": "t", "artist": "a", "position_ms": 1000}

    class Dev:
        def list_devices(self):
            return []

    sends = []
    # simulate a backend clock 120 ms ahead of the daemon clock (offset must be corrected)
    skew = 0.120

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kw):
        sends.append(kw)
        server_time = datetime.fromtimestamp(time.time() + skew, tz=timezone.utc).isoformat()
        return {"ok": True, "server_time": server_time}

    class Clock:
        def __init__(self):
            self.t = 0.0

        def monotonic(self):
            return self.t

        async def sleep(self, s):
            self.t += s
            await asyncio.sleep(0)  # yield so the driver task can run

    clock = Clock()

    async def run():
        task = asyncio.ensure_future(heartbeat_loop(Cfg(), Ctrl(), Dev(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic))
        for _ in range(20000):
            if len(sends) >= 3:
                break
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    asyncio.run(run())
    assert len(sends) >= 3
    # every beat carries the position observation timestamp (wall clock after get_state)
    assert all("position_ts" in s and s["position_ts"] > 0 for s in sends)
    # the first beat has no previous RTT/offset; later beats carry both
    assert "rtt_ms" not in sends[0] or sends[0].get("rtt_ms") is None
    assert sends[1].get("rtt_ms") is not None and sends[1]["rtt_ms"] >= 0
    # the offset corrects the simulated +120 ms backend clock skew (tolerance for RTT/2)
    off = sends[1].get("offset_ms")
    assert off is not None and abs(off - 120.0) < 60.0, f"D-521: offset must correct the skew: {off}"
