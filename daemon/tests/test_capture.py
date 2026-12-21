"""D-471/D-484 tests: loopback capture mapping (100 ms blocks, per-channel stereo RMS,
progress_ms -> block index, seek handling, ack dedup) and the heartbeat transport of
waveform_samples / waveform_ack / waveform_record_requested.

No real audio device and no real Spotify API anywhere (S-03): synthetic buffers
against the pure mapping functions, the heartbeat loop is driven with injected
send/sleep/monotonic and a stub capture.
"""

from __future__ import annotations

import asyncio

import numpy as np
import pytest

from daemon.capture import BLOCK_MS, WaveformCapture, block_index_for, rms_stereo, rms_value
from daemon.heartbeat import build_payload, heartbeat_loop


# --- pure mapping: synthetic audio buffer, no audio device ---


def test_rms_value_synthetic_buffer():
    assert rms_value([0.5] * 100) == pytest.approx(0.5)
    assert rms_value([]) == 0.0
    assert rms_value(None) == 0.0
    assert rms_value([0.0, 0.0, 0.0, 1.0]) == pytest.approx(0.5)
    assert rms_value([2.0] * 8) == 1.0  # clamped, never above 1


def test_rms_stereo_per_channel_interleaved():
    # D-484: interleaved stereo - left all 0.5, right all 0.25
    samples = [0.5, 0.25] * 50
    l, r = rms_stereo(samples, 2)
    assert l == pytest.approx(0.5)
    assert r == pytest.approx(0.25)
    assert rms_stereo([], 2) == [0.0, 0.0]
    assert rms_stereo(None, 2) == [0.0, 0.0]
    l, r = rms_stereo([2.0, 2.0] * 8, 2)
    assert l == 1.0 and r == 1.0  # clamped, never above 1


def test_rms_stereo_channel_decision_tree():
    # exactly 1 channel -> same value copied to both channels (mono upmix)
    assert rms_stereo([0.5] * 100, 1) == [pytest.approx(0.5), pytest.approx(0.5)]
    # more than 2 channels -> only the first two are evaluated (interleaved, stride 3)
    samples = [0.9, 0.5, 0.1] * 20  # L=0.9, R=0.5, extra channel ignored
    l, r = rms_stereo(samples, 3)
    assert l == pytest.approx(0.9)
    assert r == pytest.approx(0.5)


def test_block_index_for_progress_ms_mapping():
    # D-484: 100 ms blocks - floor(progress_ms / 100)
    assert BLOCK_MS == 100
    assert block_index_for(0) == 0
    assert block_index_for(99) == 0
    assert block_index_for(100) == 1
    assert block_index_for(61500) == 615
    assert block_index_for(None) == 0
    assert block_index_for("bogus") == 0


def test_ingest_block_maps_via_progress_ms_no_double_bucket():
    cap = WaveformCapture()
    assert cap.ingest_block([0.5, 0.5] * 50, 0, 2) == [pytest.approx(0.5), pytest.approx(0.5)]  # block 0
    assert cap.ingest_block([0.9, 0.9] * 50, 50, 2) is None  # same block -> no double write
    assert cap.samples_since(-1) == [[0, [pytest.approx(0.5), pytest.approx(0.5)]]]
    assert cap.ingest_block([0.9, 0.1] * 50, 100, 2) == [pytest.approx(0.9), pytest.approx(0.1)]  # block 1


def test_ingest_block_seek_back_does_not_overwrite():
    cap = WaveformCapture()
    cap.ingest_block([0.8, 0.8] * 50, 500, 2)  # block 5
    assert cap.ingest_block([0.1, 0.1] * 50, 200, 2) == [pytest.approx(0.1), pytest.approx(0.1)]  # block 2 is a new bucket
    assert cap.ingest_block([0.1, 0.1] * 50, 500, 2) is None  # seek back to block 5 -> keeps 0.8
    samples = cap.samples_since(-1)
    assert [s[0] for s in samples] == [2, 5]
    assert samples[1][1] == [pytest.approx(0.8), pytest.approx(0.8)]


def test_samples_since_and_ack_dedup():
    cap = WaveformCapture()
    for i in range(5):
        cap.ingest_block([0.1 * (i + 1)] * 20, i * 100, 1)  # mono upmix -> [v, v]
    assert [s[0] for s in cap.samples_since(-1)] == [0, 1, 2, 3, 4]
    assert [s[0] for s in cap.samples_since(2)] == [3, 4]
    cap.ack(3)
    assert [s[0] for s in cap.samples_since(2)] == [4]
    cap.ack(4)
    assert cap.samples_since(-1) == []


def test_capture_transport_gated_on_request_read_gated_on_playing():
    # D-527: the capture READ runs while a track plays (warm stream -> leading blocks are
    # buffered before the request arrives); TRANSPORT/analysis stay gated on the backend
    # request (active() = requested AND playing)
    cap = WaveformCapture()
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 0})
    assert cap.playing() is True  # read gate: playing
    assert cap.active() is False  # no backend request -> no transport/analysis
    cap.set_requested(True)
    assert cap.active() is True
    cap.sync_playback({"playing": False, "title": "T", "position_ms": 0})
    assert cap.playing() is False and cap.active() is False  # stopped -> no read, no transport
    cap.sync_playback({"playing": True, "title": "", "position_ms": 0})
    assert cap.playing() is False and cap.active() is False  # no track -> no read


def test_capture_imports_without_sounddevice_or_audio_device():
    # the module must import cleanly on headless CI (lazy audio import, S-03) and a
    # failed stream open lands in the defined no-loopback state
    cap = WaveformCapture()
    assert cap.loopback_available is False
    cap._run()  # no sounddevice / no device in CI -> no-loopback, no exception
    assert cap.loopback_available is False


# --- heartbeat transport ---


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = start

    def monotonic(self):
        return self.t

    async def sleep(self, seconds):
        self.t += seconds
        await asyncio.sleep(0)


class FakeConfig:
    heartbeat_interval_sec = 1.0
    listener_port = 9753
    app_url = "http://app.test"
    device_token = "tok"


class FakeControl:
    def get_state(self):
        return {"playing": True, "title": "T", "artist": "A", "position_ms": 1000}


class FakeDevices:
    def list_devices(self):
        return [{"id": "d1", "name": "Spk", "is_default": True}]


class StubCapture:
    """Same interface as WaveformCapture, with scripted pending samples."""

    def __init__(self):
        self.requested = False
        self.started = False
        self.pending = {}
        self.loopback_available = True
        self.playback = None
        self.targets = None  # not yet set
        self.anchors = []  # D-501: (position_ms, ts) set_anchor calls
        self.invalidated = 0  # D-501: invalidate_anchor call count
        self._output_latency_ms = 0.0  # D-538

    def set_output_latency_ms(self, ms):
        self._output_latency_ms = ms  # D-538

    def output_latency_ms(self):
        return self._output_latency_ms  # D-609: heartbeat reads it for the drain

    def sync_playback(self, playback):
        self.playback = playback

    def set_anchor(self, position_ms, monotonic_ts=None):
        self.anchors.append((position_ms, monotonic_ts))

    def invalidate_anchor(self):
        self.invalidated += 1
        self.order = getattr(self, "order", []) + ["invalidate_anchor"]

    def set_requested(self, requested):
        self.requested = requested

    def set_target_blocks(self, blocks):
        self.targets = None if blocks is None else set(blocks)

    def ensure_started(self):
        self.started = True

    def samples_since(self, ack_max):
        return [[k, self.pending[k]] for k in sorted(self.pending) if k > ack_max]

    def ack(self, max_idx):
        for k in [k for k in self.pending if k <= max_idx]:
            del self.pending[k]

    def discard_pending(self):
        self.discarded = getattr(self, "discarded", 0) + 1
        self.pending.clear()

    def take_pending_as_prev(self):  # D-545
        self.calls = getattr(self, "calls", []) + ["take_pending_as_prev"]
        self.order = getattr(self, "order", []) + ["take_pending_as_prev"]
        self.prev = dict(self.pending)
        self.pending.clear()

    def drain_tail(self, max_blocks=50, latency_ms=None):  # D-593/D-609
        self.calls = getattr(self, "calls", []) + ["drain_tail"]
        self.order = getattr(self, "order", []) + ["drain_tail"]
        self.drain_latency_ms = latency_ms
        return 0

    def prev_samples(self):  # D-545
        return [[k, self.prev[k]] for k in sorted(getattr(self, "prev", {}))]

    def ack_prev(self):  # D-545
        self.prev = {}

    def analysis(self):
        return {"track_key": None, "track_mode": None, "bpm": None}  # D-519: no evaluated values in stubs

    def final_analysis(self):
        return {"track_key": None, "track_mode": None, "bpm": None}  # D-524: stub has no end values

    def reset_analysis(self):
        self.analysis_resets = getattr(self, "analysis_resets", 0) + 1  # D-519


async def _drive(clock, sends, responses, capture, max_beats=3):
    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "include_heavy": include_heavy, "playback": playback, **kwargs})
        return responses[len(sends) - 1] if len(sends) <= len(responses) else {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), FakeControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=capture)
    )
    try:
        for _ in range(10000):
            if len(sends) >= max_beats:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


async def test_heartbeat_loop_transports_samples_and_applies_ack():
    clock = FakeClock()
    cap = StubCapture()
    cap.pending = {0: [0.5, 0.4], 1: [0.7, 0.7], 2: [0.6, 0.6]}  # D-484: [l, r] pairs
    sends = []
    req = {"spotify_track_id": "t1", "duration_ms": 10000}
    responses = [
        {"ok": True, "waveform_record_requested": req},
        {"ok": True, "waveform_ack": 2, "waveform_record_requested": req},
        {"ok": True, "waveform_record_requested": req},
    ]
    await _drive(clock, sends, responses, cap)
    assert cap.requested is True
    assert cap.started is True  # D-527: playing started the capture (warm stream)
    # D-591: samples are transported on EVERY beat while playing - no request gate in
    # the daemon anymore (the backend discards unrequested samples, D-592)
    assert sends[0]["waveform_samples"] == [[0, [0.5, 0.4]], [1, [0.7, 0.7]], [2, [0.6, 0.6]]]
    assert sends[1]["waveform_samples"] == [[0, [0.5, 0.4]], [1, [0.7, 0.7]], [2, [0.6, 0.6]]]  # not yet acked
    assert "waveform_samples" not in sends[2]  # acked -> silent again
    assert cap.pending == {}  # confirmed samples deleted locally


async def test_heartbeat_loop_silent_without_playing_but_samples_while_playing_without_request():
    clock = FakeClock()
    cap = StubCapture()
    cap.pending = {3: [0.5, 0.5]}
    sends = []
    await _drive(clock, sends, [{"ok": True}] * 3, cap)
    assert cap.requested is False
    assert cap.started is True  # D-527: the stream starts at play start (warm capture)
    # D-591: no request gate in the daemon anymore - samples flow on every beat while
    # playing (the backend discards them without an active session, D-592)
    assert all(s.get("waveform_samples") == [[3, [0.5, 0.5]]] for s in sends)
    assert all("waveform_events" in s for s in sends)  # D-591: every beat carries the position event
    assert all(s["waveform_events"][0]["type"] == "position" for s in sends)


async def test_heartbeat_loop_resends_until_ack():
    clock = FakeClock()
    cap = StubCapture()
    cap.pending = {0: [0.5, 0.5], 1: [0.7, 0.7], 2: [0.9, 0.9]}
    sends = []
    req = {"spotify_track_id": "t1", "duration_ms": 10000}
    responses = [
        {"ok": True, "waveform_record_requested": req},
        {"ok": True, "waveform_record_requested": req},  # no ack yet
        {"ok": True, "waveform_ack": 1, "waveform_record_requested": req},
        {"ok": True, "waveform_record_requested": req},
    ]
    await _drive(clock, sends, responses, cap, max_beats=4)
    assert sends[0]["waveform_samples"] == [[0, [0.5, 0.5]], [1, [0.7, 0.7]], [2, [0.9, 0.9]]]  # D-591: while playing, no request gate
    assert sends[1]["waveform_samples"] == [[0, [0.5, 0.5]], [1, [0.7, 0.7]], [2, [0.9, 0.9]]]  # resend until acked
    assert sends[2]["waveform_samples"] == [[0, [0.5, 0.5]], [1, [0.7, 0.7]], [2, [0.9, 0.9]]]  # ack of beat 2 arrives with its response
    assert sends[3]["waveform_samples"] == [[2, [0.9, 0.9]]]  # only unacked samples afterwards
    assert cap.pending == {2: [0.9, 0.9]}


def test_capture_discard_pending_clears_unacked_samples():
    # D-480: on a track change all not-yet-acked samples are dropped (they belong to
    # the previous track and must never be merged into the new track's row)
    cap = WaveformCapture()
    cap.ingest_block([0.1, 0.2], 0, 2)
    cap.ingest_block([0.3, 0.4], 180000, 2)  # block 1800 of the previous track (D-484)
    assert [s[0] for s in cap.samples_since(-1)] == [0, 1800]
    cap.discard_pending()
    assert cap.samples_since(-1) == []
    cap.ingest_block([0.1, 0.1], 0, 2)  # the new track records from block 0 again
    assert [k for k, _ in cap.samples_since(-1)] == [0]


# --- D-545: prev buffer - pending samples of the previous track ride with the change beat ---


def test_d545_take_pending_as_prev_moves_atomically_and_clears_pending():
    cap = WaveformCapture()
    cap.ingest_block_index([0.1, 0.2], 1700, 2)
    cap.ingest_block_index([0.3, 0.4], 1800, 2)
    cap.take_pending_as_prev()
    assert cap.samples_since(-1) == []  # pending empty after the split
    assert cap.prev_samples() == [[1700, [0.1, 0.2]], [1800, [0.3, 0.4]]]
    # new track samples stay separate from the prev batch
    cap.ingest_block([0.5, 0.5], 0, 2)
    assert [k for k, _ in cap.samples_since(-1)] == [0]
    assert [s[0] for s in cap.prev_samples()] == [1700, 1800]


def test_d545_prev_samples_sorted_and_ack_prev_empties_only_prev():
    cap = WaveformCapture()
    cap.ingest_block_index([0.1, 0.1], 1800, 2)
    cap.ingest_block_index([0.2, 0.2], 1700, 2)  # ingest order must not matter
    cap.take_pending_as_prev()
    assert [s[0] for s in cap.prev_samples()] == [1700, 1800]  # sorted by block index
    cap.ingest_block_index([0.5, 0.5], 0, 2)  # new track block
    cap.ack_prev()
    assert cap.prev_samples() == []
    assert [k for k, _ in cap.samples_since(-1)] == [0]  # ack_prev never touches _pending
    # the regular ack never touches the prev buffer either (no ack collision in either direction)
    cap.ingest_block_index([0.3, 0.3], 1750, 2)
    cap.take_pending_as_prev()
    cap.ack(2000)  # a high regular ack (e.g. of the new track's indices) must not clear prev
    assert [s[0] for s in cap.prev_samples()] == [0, 1750]  # block 0 was pending at the split, it moved along
    assert cap.samples_since(-1) == []


def test_d545_unacked_prev_batch_dropped_with_warning(caplog):
    cap = WaveformCapture()
    cap.ingest_block_index([0.1, 0.1], 1800, 2)
    cap.take_pending_as_prev()  # first change: prev = {1800}, not yet acked
    cap.ingest_block_index([0.2, 0.2], 50, 2)
    with caplog.at_level(logging.WARNING, logger="daemon.capture"):
        cap.take_pending_as_prev()  # second change before the ack: older batch dropped
    assert any("unacked prev" in r.message for r in caplog.records)
    assert [s[0] for s in cap.prev_samples()] == [50]  # the newer batch wins
    cap.ack_prev()
    assert cap.prev_samples() == []


def test_build_payload_waveform_fields():
    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False,
                            playback={"playing": True, "title": "T"}, waveform_samples=[[0, [0.5, 0.5]]])
    assert payload["waveform_samples"] == [[0, [0.5, 0.5]]]
    assert "loopback_available" not in payload  # heavy-only
    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False,
                            playback={"playing": True, "title": "T"}, waveform_samples=[])
    assert "waveform_samples" not in payload  # empty -> field omitted entirely
    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=True,
                            playback={"playing": True, "title": "T"}, loopback_available=False)
    assert payload["loopback_available"] is False


# --- D-477: Linux loopback via the Pulse/PipeWire subprocess chain (no audio device, S-03) ---

import io
import logging
import shutil
import struct
import subprocess
import sys

from daemon.capture import BLOCK_FRAMES, _LinuxLoopbackStream


def _pcm_block(amplitude: float, frames: int = BLOCK_FRAMES) -> bytes:
    """D-484: one 100 ms block of raw interleaved s16le stereo PCM
    (frames * 2 channels * 2 bytes = 4410 * 4 = 17640 bytes at 44100 Hz)."""
    return struct.pack("<%dh" % (frames * 2), *([int(amplitude * 32767)] * (frames * 2)))


class _FakeProc:
    """Subprocess stand-in: stdout is a BytesIO with scripted PCM, no real process."""

    def __init__(self, data: bytes):
        self.stdout = io.BytesIO(data)
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def test_linux_reader_s16le_rms_and_block_boundaries():
    # D-484: one read of BLOCK_FRAMES frames consumes one 100 ms stereo block
    data = _pcm_block(0.5) + _pcm_block(0.25)  # two 100 ms blocks = 2 * 17640 bytes
    stream = _LinuxLoopbackStream(_FakeProc(data), 44100, channels=2)
    samples1, overflowed = stream.read(frames=BLOCK_FRAMES)
    assert overflowed is False
    assert len(samples1) == BLOCK_FRAMES * 2  # interleaved stereo
    assert rms_stereo(samples1, 2) == [pytest.approx(0.5, abs=1e-3), pytest.approx(0.5, abs=1e-3)]
    samples2, _ = stream.read(frames=BLOCK_FRAMES)
    assert len(samples2) == BLOCK_FRAMES * 2
    assert rms_stereo(samples2, 2) == [pytest.approx(0.25, abs=1e-3), pytest.approx(0.25, abs=1e-3)]
    with pytest.raises(RuntimeError):
        stream.read(frames=BLOCK_FRAMES)  # EOF -> defined stream-ended error, no partial block


def test_linux_default_monitor_device_resolution(monkeypatch):
    cap = WaveformCapture()
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

    class _Ok:
        returncode = 0
        stdout = "alsa_output.pci-0000_00_1f.3.analog-stereo\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Ok())
    assert cap._default_monitor_device() == "alsa_output.pci-0000_00_1f.3.analog-stereo.monitor"

    class _Fail:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Fail())
    assert cap._default_monitor_device() == "@DEFAULT_MONITOR@"  # pactl fails -> generic selector
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "pactl" else f"/usr/bin/{name}")
    assert cap._default_monitor_device() == "@DEFAULT_MONITOR@"  # no pactl -> generic selector


def test_linux_missing_tools_stay_no_loopback(monkeypatch, caplog):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: None)  # no parecord/pactl/pw-record anywhere
    cap = WaveformCapture()
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 0})
    with caplog.at_level(logging.WARNING):
        cap._run()
    assert cap.loopback_available is False  # defined no-loopback state, no error path
    assert cap.samples_since(-1) == []  # nothing recorded -> no waveform_samples are ever sent
    assert any("no-loopback" in r.getMessage() for r in caplog.records)


def test_linux_run_uses_anchor_interpolation_and_never_calls_get_state(monkeypatch):
    # D-501: the capture loop must not call control.get_state() per block (slow MPRIS
    # chain) - block indices come from the heartbeat-set anchor via interpolation
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    blocks = _pcm_block(0.8) + _pcm_block(0.4) + _pcm_block(0.1)  # three 100 ms blocks

    class _Clock:
        t = 0.0

        def monotonic(self):
            return self.t

    clock = _Clock()

    class _ClockBytesIO(io.BytesIO):
        def read(self, n=-1):
            clock.t += 0.1  # one 100 ms block of wall time per read
            return super().read(n)

    proc = _FakeProc.__new__(_FakeProc)
    proc.stdout = _ClockBytesIO(blocks)
    proc.terminated = False
    proc.killed = False
    factory_calls = []

    def factory(cmd, **kwargs):
        factory_calls.append(cmd)
        return proc

    class _Ctrl:
        def get_state(self):
            raise AssertionError("capture loop must not call get_state() per block (D-501)")

    cap = WaveformCapture(control=_Ctrl(), process_factory=factory, monotonic=clock.monotonic)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 500})
    cap.set_anchor(500, clock.t)  # heartbeat set the anchor before the first record request
    cap._run()  # ingests 3 blocks, the 4th read hits EOF -> stream-ended warning, run returns
    cmd = factory_calls[0]
    assert cmd[0] == "parecord"
    assert "--raw" in cmd and "--format=s16le" in cmd and "--rate=44100" in cmd and "--channels=2" in cmd  # D-484: stereo
    assert any(a.startswith("--device=") for a in cmd)
    samples = cap.samples_since(-1)
    # D-607: anchor (500 ms) snaps the basis to (500 - 0 - 50) // 100 = 4; every read then
    # advances the index by exactly 1 (frame count, no wall clock) -> 4, 5, 6
    assert [s[0] for s in samples] == [4, 5, 6]
    assert samples[0][1] == [pytest.approx(0.8, abs=1e-3), pytest.approx(0.8, abs=1e-3)]
    assert samples[1][1] == [pytest.approx(0.4, abs=1e-3), pytest.approx(0.4, abs=1e-3)]
    assert samples[2][1] == [pytest.approx(0.1, abs=1e-3), pytest.approx(0.1, abs=1e-3)]
    assert proc.terminated is True  # stream closed on exit


def test_capture_target_blocks_filter_d493():
    # D-493: with a target set only those blocks are captured; without a list (None)
    # everything is captured (unchanged behaviour)
    cap = WaveformCapture()
    cap.set_target_blocks([5, 6])
    assert cap.ingest_block([0.5, 0.5] * 50, 500, 2) == [pytest.approx(0.5), pytest.approx(0.5)]  # block 5: captured
    assert cap.ingest_block([0.9, 0.9] * 50, 600, 2) == [pytest.approx(0.9), pytest.approx(0.9)]  # block 6: captured
    assert cap.ingest_block([0.1, 0.1] * 50, 700, 2) is None  # block 7: not in the set -> skipped
    assert cap.ingest_block([0.1, 0.1] * 50, 400, 2) is None  # block 4: not in the set -> skipped
    assert [k for k, _ in cap.samples_since(-1)] == [5, 6]
    cap.set_target_blocks(None)  # no list -> record everything again
    assert cap.ingest_block([0.2, 0.2] * 50, 700, 2) == [pytest.approx(0.2), pytest.approx(0.2)]
    cap.set_target_blocks([])  # empty set -> capture nothing
    assert cap.ingest_block([0.3, 0.3] * 50, 800, 2) is None
    assert [k for k, _ in cap.samples_since(-1)] == [5, 6, 7]


async def test_heartbeat_passes_missing_blocks_to_capture():
    # D-493/D-497: in mode "partial_refetch" the missing_blocks list reaches
    # capture.set_target_blocks; a request in any other mode (or without the mode)
    # resets to None = "capture everything"
    clock = FakeClock()
    cap = StubCapture()
    sends = []
    req = {"spotify_track_id": "t1", "duration_ms": 10000, "mode": "partial_refetch", "missing_blocks": [0, 1, 2]}
    responses = [
        {"ok": True, "waveform_record_requested": req},
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "t1", "duration_ms": 10000, "mode": "initial"}},
    ]
    await _drive(clock, sends, responses, cap, max_beats=2)
    # the second response is mode "initial" (no missing_blocks) -> reset to None
    assert cap.targets is None


async def test_heartbeat_recording_mode_transport():
    # D-497: only mode "partial_refetch" limits the capture to missing_blocks;
    # initial/full_revalidation capture the whole track even if a list is present
    clock = FakeClock()
    cap = StubCapture()
    sends = []
    responses = [
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "t1", "duration_ms": 10000, "mode": "initial", "missing_blocks": [5, 6]}},
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "t1", "duration_ms": 10000, "mode": "full_revalidation"}},
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "t1", "duration_ms": 10000, "mode": "partial_refetch", "missing_blocks": [7, 8]}},
    ]
    await _drive(clock, sends, responses, cap, max_beats=3)
    # final state after beat 3: partial_refetch with [7, 8] -> targets are exactly those
    assert cap.targets == {7, 8}


# --- D-591: protocol v2 - request object, events list, samples while playing ---


async def test_d591_v2_request_object_action_scope_and_analysis_flags():
    # D-591: the v2 request object - action "start" with scope "partial" sets exactly the
    # missing_blocks targets; action "stop" withdraws the request; the analysis flags of
    # the request gate the transported analysis/feature fields (legacy request without
    # action/analysis -> start + all flags on)
    clock = FakeClock()
    cap = StubCapture()
    sends = []
    responses = [
        {"ok": True, "waveform_record_requested": {"action": "start", "spotify_track_id": "t1", "duration_ms": 10000, "scope": "partial", "missing_blocks": [5, 6], "warmup": "warm", "analysis": {"features": True, "bpm": False, "key": True}}},
        {"ok": True, "waveform_record_requested": {"action": "start", "spotify_track_id": "t1", "duration_ms": 10000, "scope": "full", "analysis": {"features": False, "bpm": True, "key": True}}},
        {"ok": True, "waveform_record_requested": {"action": "stop", "spotify_track_id": "t1", "duration_ms": 10000, "scope": "full"}},
        {"ok": True},  # no request -> not recording
    ]
    await _drive(clock, sends, responses, cap, max_beats=4)
    assert cap.targets is None  # beat 2 (scope full) reset the targets, stop kept them
    assert cap.requested is False  # the stop request withdrew it


async def test_d591_analysis_flags_filter_transported_values():
    # D-591: analysis {"bpm": False} suppresses the bpm field; features False suppresses
    # feature_flags; a legacy request (no analysis object) transports everything
    clock = FakeClock()

    class FlagCap(StubCapture):
        def __init__(self):
            super().__init__()
            self.pending = {0: [0.5, 0.5]}

        def analysis(self):
            return {"track_key": 3, "track_mode": 1, "bpm": 128.0}

        def flags_since(self, ack_max):
            return [[0, ["zaag"]]]

    cap = FlagCap()
    sends = []
    responses = [
        {"ok": True, "waveform_record_requested": {"action": "start", "spotify_track_id": "t1", "scope": "full", "analysis": {"features": True, "bpm": False, "key": True}}},
        {"ok": True, "waveform_record_requested": {"action": "start", "spotify_track_id": "t1", "scope": "full", "analysis": {"features": False, "bpm": True, "key": False}}},
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "t1", "mode": "initial"}},  # legacy: all on
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "t1", "mode": "initial"}},
    ]
    await _drive(clock, sends, responses, cap, max_beats=4)
    # the analysis transport is gated on the request of the PREVIOUS beat (recording_active)
    assert "analysis" not in sends[0]  # no request seen yet
    a1 = sends[1].get("analysis", {})
    assert a1.get("track_key") == 3 and a1.get("track_mode") == 1 and "bpm" not in a1  # bpm flag off
    assert sends[1].get("feature_flags") == [[0, ["zaag"]]]  # features flag on
    a2 = sends[2].get("analysis", {})
    assert a2.get("bpm") == 128.0 and "track_key" not in a2  # key flag off
    assert "feature_flags" not in sends[2]  # features flag off
    a3 = sends[3].get("analysis", {})
    assert a3.get("bpm") == 128.0 and a3.get("track_key") == 3  # legacy request -> all on
    assert sends[3].get("feature_flags") == [[0, ["zaag"]]]


async def test_d591_waveform_events_position_track_change_pause_shuffle_loop():
    # D-591: every beat carries a position event; state changes since the last SENT beat
    # are appended (track_change / pause / shuffle / loop)
    from daemon.heartbeat import heartbeat_loop

    clock = FakeClock()

    class SeqControl:
        def get_state(self):
            if clock.t < 1001.0:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": 1000, "shuffle": False, "loop": "off"}
            if clock.t < 1002.0:
                return {"playing": True, "title": "B", "artist": "Y", "position_ms": 500, "shuffle": True, "loop": "track"}
            return {"playing": False, "title": "B", "artist": "Y", "position_ms": 900, "shuffle": True, "loop": "track"}

    cap = StubCapture()
    cap.pending = {}
    sends = []

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback, **kwargs})
        return {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), SeqControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 3:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    ev0 = sends[0]["waveform_events"]
    # first beat: position entry plus the INITIAL shuffle/loop state (reported once)
    assert ev0[0]["type"] == "position" and ev0[0]["position_ms"] == 1000
    assert {"type": "shuffle", "enabled": False} in ev0 and {"type": "loop", "mode": "off"} in ev0
    ev1 = [e for e in sends[1]["waveform_events"] if e["type"] != "position"]
    assert {"type": "track_change", "title": "B", "artist": "Y", "playing": True} in ev1
    assert {"type": "shuffle", "enabled": True} in ev1
    assert {"type": "loop", "mode": "track"} in ev1
    ev2 = [e for e in sends[2]["waveform_events"] if e["type"] != "position"]
    assert ev2 == [{"type": "pause", "title": "B", "artist": "Y"}]  # same title, playing -> false


async def test_d591_build_payload_carries_waveform_events():
    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False,
                            playback={"playing": True, "title": "T"}, waveform_events=[{"type": "position", "position_ms": 5}])
    assert payload["waveform_events"] == [{"type": "position", "position_ms": 5}]
    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False,
                            playback={"playing": True, "title": "T"}, waveform_events=[])
    assert "waveform_events" not in payload  # empty -> field omitted (downward compatible)


# --- D-593: FIONREAD tail drain before take_pending_as_prev ---


def test_d593_fionread_queued_bytes_on_a_real_pipe():
    import os

    from daemon.capture import _fionread_bytes

    r, w = os.pipe()
    try:
        assert _fionread_bytes(r) == 0
        os.write(w, b"x" * 17640)
        assert _fionread_bytes(r) == 17640
        os.write(w, b"y" * 100)
        assert _fionread_bytes(r) == 17740
    finally:
        os.close(r)
        os.close(w)


def test_d593_drain_tail_ingests_queued_blocks_with_last_anchor():
    from daemon.capture import BLOCK_FRAMES

    class FakeStream:
        channels = 2

        def __init__(self, blocks):
            self._blocks = list(blocks)

        def queued_bytes(self):
            return len(self._blocks) * 17640

        def read(self, frames):
            assert frames == BLOCK_FRAMES
            return np.asarray(self._blocks.pop(0), dtype=np.float64), False

    class _Clock:
        t = 100.0

        def monotonic(self):
            return self.t

    clock = _Clock()
    cap = WaveformCapture(monotonic=clock.monotonic)
    cap.set_anchor(1000, 100.0)  # last valid anchor before the track change

    class AdvStream(FakeStream):
        def read(self, frames):
            clock.t += 0.1  # one 100 ms block of time per read
            return super().read(frames)

    cap._stream = AdvStream([[0.5] * (BLOCK_FRAMES * 2), [0.7] * (BLOCK_FRAMES * 2)])
    drained = cap.drain_tail()
    assert drained == 2
    samples = cap.samples_since(-1)
    # D-607: anchor (1000 ms) snaps the basis to (1000 - 50) // 100 = 9; the two drained
    # reads advance the frame-based index by exactly 1 each -> 9, 10
    assert [s[0] for s in samples] == [9, 10]
    assert samples[0][1] == [pytest.approx(0.5), pytest.approx(0.5)]
    # no stream / no queued_bytes -> defined 0
    cap._stream = None
    assert cap.drain_tail() == 0


async def test_d593_heartbeat_drains_tail_before_take_pending_as_prev():
    from daemon.heartbeat import heartbeat_loop

    clock = FakeClock()

    class FlipControl:
        def get_state(self):
            if clock.t < 1001.5:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": 180000}
            return {"playing": True, "title": "B", "artist": "Y", "position_ms": 500}

    cap = StubCapture()
    cap.pending = {1800: [0.9, 0.9]}
    sends = []
    responses = [
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "A", "duration_ms": 200000}},
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "A", "duration_ms": 200000}},
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "A", "duration_ms": 200000}},
        {"ok": True, "waveform_record_requested": {"spotify_track_id": "B", "duration_ms": 100000, "action": "start", "scope": "full"}},
    ]

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback, **kwargs})
        return responses[len(sends) - 1] if len(sends) <= len(responses) else {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), FlipControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 4:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    # the change beat (sends[3], flip at t=1001.5) ran drain_tail BEFORE take_pending_as_prev
    assert cap.calls == ["drain_tail", "take_pending_as_prev"]
    assert sends[3]["waveform_samples_prev"] == [[1800, [0.9, 0.9]]]
    # D-609: the drain ran with the capture's effective output latency (reads the real
    # latency long) and BEFORE the anchor was invalidated (old anchor still set at drain)
    assert cap.drain_latency_ms == 0.0  # stub default latency
    assert cap.invalidated >= 1  # invalidated only AFTER the drain (order in cap.calls)


async def test_d609_drain_runs_with_old_anchor_before_invalidate():
    # D-609: at a track change the heartbeat drains the tail and moves the pending
    # samples to prev BEFORE invalidate_anchor()/reset_analysis() - the old anchor is
    # still in place during the drain, the stream is NOT closed (no close call exists)
    from daemon.heartbeat import heartbeat_loop

    clock = FakeClock()

    class FlipControl:
        def get_state(self):
            if clock.t < 1001.5:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": 180000}
            return {"playing": True, "title": "B", "artist": "Y", "position_ms": 500}

    cap = StubCapture()
    cap.pending = {1800: [0.9, 0.9]}
    sends = []

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback, **kwargs})
        return {"ok": True, "waveform_record_requested": {"spotify_track_id": "A", "duration_ms": 200000}}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), FlipControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 4:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    # order at the change beat: drain_tail -> take_pending_as_prev -> invalidate_anchor
    assert cap.order[:3] == ["drain_tail", "take_pending_as_prev", "invalidate_anchor"], cap.order


def test_d609_drain_tail_reads_at_least_latency_long():
    # D-609: with latency_ms set, the drain reads at least latency/BLOCK_MS blocks even
    # when FIONREAD reports less (the loopback buffer holds ~latency of old audio)
    from daemon.capture import BLOCK_FRAMES

    class _Clock:
        t = 100.0

        def monotonic(self):
            return self.t

    clock = _Clock()

    class LatStream:
        channels = 2

        def __init__(self, blocks):
            self._blocks = list(blocks)

        def queued_bytes(self):
            return 17640  # FIONREAD sees only ONE queued block

        def read(self, frames):
            clock.t += 0.1
            return np.asarray(self._blocks.pop(0), dtype=np.float64), False

    cap = WaveformCapture(monotonic=clock.monotonic)
    cap.set_anchor(1000, 100.0)  # old anchor, basis (1000-50)//100 = 9
    cap._stream = LatStream([[0.5] * (BLOCK_FRAMES * 2) for _ in range(5)])
    drained = cap.drain_tail(latency_ms=500.0)  # 500 ms -> 5 blocks despite FIONREAD=1
    assert drained == 5
    assert [s[0] for s in cap.samples_since(-1)] == [9, 10, 11, 12, 13]  # old basis, +1 per read
    # without latency_ms only the queued block is drained
    cap2 = WaveformCapture(monotonic=clock.monotonic)
    cap2.set_anchor(1000, 100.0)
    cap2._stream = LatStream([[0.5] * (BLOCK_FRAMES * 2) for _ in range(5)])
    assert cap2.drain_tail() == 1


# --- D-607: monotonic frame-count block index (replaces the D-595 burst-correction path) ---


class _BurstStream:
    """Fake loopback stream: queued_bytes() script per read (Linux FIONREAD path) or
    None (Windows path -> read-duration proxy); each read advances the clock."""

    channels = 2

    def __init__(self, clock, blocks, queued_script=None, read_advance=0.1):
        self._clock = clock
        self._blocks = list(blocks)
        self._queued_script = list(queued_script) if queued_script is not None else None
        self._read_advance = read_advance

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def queued_bytes(self):
        if self._queued_script is None:
            raise AttributeError("no queued_bytes on this stream")  # Windows path: getattr finds none... keep method but flag
        return self._queued_script.pop(0) if self._queued_script else 0

    def read(self, frames):
        self._clock.t += self._read_advance
        return np.asarray(self._blocks.pop(0), dtype=np.float64), False


def test_d607_burst_after_stall_lands_on_consecutive_indices(monkeypatch):
    # D-607 (ersetzt D-595): after a stall the pipe holds 3 blocks - with the frame-count
    # index the burst cannot collapse onto the live index: every read advances the index
    # by exactly 1, so the three burst blocks land on consecutive indices by construction
    class _Clock:
        t = 0.0

        def monotonic(self):
            return self.t

    clock = _Clock()
    blocks = [[0.8] * (BLOCK_FRAMES * 2) for _ in range(3)]
    stream = _BurstStream(clock, blocks, queued_script=[3 * 17640, 0, 0], read_advance=0.1)

    cap = WaveformCapture(monotonic=clock.monotonic)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 500})
    cap.set_anchor(500, clock.t)
    monkeypatch.setattr(cap, "_open_stream", lambda: stream)
    cap._run()  # 3 blocks, 4th read hits EOF -> stream-ended warning, run returns
    idxs = [s[0] for s in cap.samples_since(-1)]
    # anchor (500 ms) -> basis (500 - 50) // 100 = 4; three reads -> 4, 5, 6 (strictly
    # monotonic, no collapse - the old wallclock mapping produced 5, 6, 7 with the
    # burst collapsing onto the live index)
    assert idxs == [4, 5, 6]


def test_d607_fast_burst_reads_stay_monotonic(monkeypatch):
    # D-607: read-duration no longer enters the index path at all (Windows pendant of
    # the old D-595 proxy) - even reads completing in 20 ms get consecutive indices
    class _Clock:
        t = 0.0

        def monotonic(self):
            return self.t

    clock = _Clock()
    blocks = [[0.8] * (BLOCK_FRAMES * 2) for _ in range(2)]

    class WinStream(_BurstStream):
        def queued_bytes(self):
            raise AttributeError  # no FIONREAD on this path

    stream = WinStream(clock, blocks, queued_script=None, read_advance=0.02)
    cap = WaveformCapture(monotonic=clock.monotonic)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 500})
    cap.set_anchor(500, clock.t)
    monkeypatch.setattr(cap, "_open_stream", lambda: stream)
    cap._run()
    idxs = [s[0] for s in cap.samples_since(-1)]
    # basis 4, two fast reads -> 4, 5 (the old read-duration proxy mapped them to 3, 4)
    assert idxs == [4, 5]


def test_d607_index_rises_by_exactly_one_per_read(monkeypatch):
    # D-607 invariant: within one stream epoch the block index is a strictly monotonic
    # function of the consumed frame count - each index occurs at most once
    class _Clock:
        t = 0.0

        def monotonic(self):
            return self.t

    clock = _Clock()
    blocks = [[0.5] * (BLOCK_FRAMES * 2) for _ in range(5)]
    stream = _BurstStream(clock, blocks, read_advance=0.1)
    cap = WaveformCapture(monotonic=clock.monotonic)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 1000})
    cap.set_anchor(1000, clock.t)
    monkeypatch.setattr(cap, "_open_stream", lambda: stream)
    cap._run()
    idxs = [s[0] for s in cap.samples_since(-1)]
    assert idxs == [9, 10, 11, 12, 13]  # basis (1000-50)//100 = 9, +1 per read, no gaps/dups


def test_d607_block_index_collision_free_by_construction():
    # P1 invariant: the index is a pure function of the consumed frame count plus the
    # snap basis - within a stream epoch every read yields a fresh index (no wall clock,
    # no FIONREAD), so a collision is impossible and each index is used at most once
    cap = WaveformCapture(monotonic=lambda: 0.0)
    cap.set_anchor(5000, 0.0)  # basis (5000 - 50) // 100 = 49
    idxs = [cap.block_index_for_read() for _ in range(200)]
    assert idxs == list(range(49, 49 + 200))  # strictly monotonic, +1 per read
    assert len(set(idxs)) == len(idxs)  # each index at most once per stream epoch
    # a seek snap re-bases but still never repeats within the new epoch segment
    cap.set_anchor(50000, 20.0)  # deviation > 500 ms -> snap, basis 499
    idxs2 = [cap.block_index_for_read() for _ in range(10)]
    assert idxs2 == list(range(499, 499 + 10))


def test_d591_listener_waveform_record_accepts_v2_object(monkeypatch):
    # D-591: the listener command waveform_record takes the v2 request object
    # (action/scope/missing_blocks); legacy mode-only args still work
    from daemon import listener as listener_mod

    class Cap:
        def __init__(self):
            self.targets = "unset"
            self.requested = False
            self.started = False

        def set_target_blocks(self, blocks):
            self.targets = None if blocks is None else set(blocks)

        def set_requested(self, r):
            self.requested = r

        def ensure_started(self):
            self.started = True

    cap = Cap()
    assert listener_mod._apply_waveform_record(cap, {"action": "start", "scope": "partial", "missing_blocks": [3, 4]}) is True
    assert cap.targets == {3, 4} and cap.requested is True and cap.started is True
    assert listener_mod._apply_waveform_record(cap, {"action": "start", "scope": "full"}) is True
    assert cap.targets is None
    assert listener_mod._apply_waveform_record(cap, {"action": "stop"}) is True
    assert cap.requested is False
    # legacy form: mode partial_refetch without action/scope
    assert listener_mod._apply_waveform_record(cap, {"mode": "partial_refetch", "missing_blocks": [9]}) is True
    assert cap.targets == {9} and cap.requested is True


# --- D-501: anchor interpolation (heartbeat-set anchor, no get_state per block) ---


def test_anchor_interpolation_mapping_invalidate_and_seek_snap():
    cap = WaveformCapture(monotonic=lambda: 100.0)
    # no anchor -> blocks discarded (defined state), frames still counted
    assert cap.block_index_for_read() is None
    cap.set_anchor(1000, 100.0)  # snap: basis = (1000 - 0 - 50) // 100 = 9
    # D-607: each read advances the frame-count index by exactly 1
    assert cap.block_index_for_read() == 9
    assert cap.block_index_for_read() == 10
    assert cap.block_index_for_read() == 11
    # seek: new anchor deviates > 500 ms from the extrapolated position -> snap
    cap.set_anchor(9000, 100.6)  # extrapolated would be 1000+600=1600, deviation 7400 ms
    assert cap.block_index_for_read() == 89  # new basis (9000 - 50) // 100 = 89
    # dedup still prevents rewriting old indices after a seek back
    cap.ingest_block_index([0.9, 0.9] * 50, 89, 2)
    cap.set_anchor(1000, 100.8)  # extrapolated 9200, deviation 8200 -> snap back, basis 9
    assert cap.block_index_for_read() == 9
    cap.ingest_block_index([0.1, 0.1] * 50, 9, 2)  # block 9 (first write wins)
    cap.set_anchor(5000, 101.0)  # seek forward again, basis 49
    assert cap.ingest_block_index([0.2, 0.2] * 50, 9, 2) is None  # old index -> no rewrite
    cap.invalidate_anchor()
    assert cap.block_index_for_read() is None  # invalidated -> discard
    # invalid position values are ignored
    cap.set_anchor("bogus", 100.0)
    assert cap.block_index_for_read() is None


def test_slow_quantized_get_state_keeps_full_block_coverage():
    # D-501 acceptance: the simulated stream delivers continuous 100 ms blocks; the
    # get_state stub is slow (250 ms) and quantizes the position to 500 ms steps, and
    # anchors are set at the heartbeat cadence (every 0.5 s while recording, D-502).
    # Acceptance: >= 95% of the indices 0..N are written exactly once and there is no
    # gap inside the captured indices. The pre-fix code (get_state per block) does
    # not pass this test - simulated inline below. Integer milliseconds keep the
    # simulation free of float accumulation noise.
    n_blocks = 300  # 30 s of audio, one 100 ms block per step
    t_ms = 0
    next_beat_ms = 0
    cap = WaveformCapture(monotonic=lambda: t_ms / 1000.0)
    for _i in range(n_blocks):
        if t_ms >= next_beat_ms:
            pos = (t_ms + 120) // 500 * 500  # position quantized to 500 ms steps
            cap.set_anchor(pos, t_ms / 1000.0)  # heartbeat beat after its (slow) get_state
            next_beat_ms = t_ms + 500
        t_ms += 100  # one 100 ms block read completes
        idx = cap.block_index_for_read()  # D-607: frame-count based, +1 per read
        if idx is not None:
            cap.ingest_block_index([0.5, 0.5] * 50, idx, 2)
    idxs = sorted(k for k, _ in cap.samples_since(-1))
    assert idxs and idxs == list(range(0, idxs[-1] + 1)), f"gap inside the captured indices: {idxs[:20]}..."
    assert len(idxs) >= 0.95 * n_blocks, f"coverage too low: {len(idxs)}/{n_blocks}"
    # contrast: the pre-fix mapping (slow quantized get_state PER BLOCK, 250 ms latency,
    # audio read blocked meanwhile) drifts and skips indices
    old_written = set()
    wall_ms = 0
    for _i in range(n_blocks):
        wall_ms += 100  # audio block read
        wall_ms += 250  # get_state() latency inside the same loop iteration
        old_written.add(wall_ms // 500 * 500 // 100)
    old_max = max(old_written)
    old_cov = len(old_written) / (old_max + 1)
    assert old_cov < 0.95, "pre-fix simulation must fail the acceptance (test does not discriminate)"


# --- D-527: recording completeness of one uninterrupted play (measured, then fixed) ---
#
# Measurement (see commit message): with the capture stream COLD (opened only when the
# record request arrives, pre-D-527 behavior) the first read maps to index
# k = floor((get_state + rtt + open + 50 ms) / 100 ms) >= 3, so the leading blocks 0..k-1 are
# never captured (measured: first captured index 4..8 for g = 100..500 ms, coverage
# 96.4..98.0% but with a hole at the start). With a WARM stream (started at play start,
# the D-527 fix) the first read maps to index 0 and the play is captured completely.


def _d527_simulate_play(n_blocks: int, g_ms: int, warm: bool, rtt_ms: int = 50, open_ms: int = 200):
    """One uninterrupted play of n_blocks 100 ms blocks through the REAL WaveformCapture
    frame-count mapping (D-607). Beats every 500 ms; get_state takes g_ms and the position
    is observed at call END, so the anchor (pos, ts=call end) is exact (D-507).
    warm=True: reads from the first block (stream already open at play start);
    warm=False: reads start when the record request arrives + stream open (cold start)."""
    cap = WaveformCapture(monotonic=lambda: 0.0)
    end_ms = n_blocks * 100
    t_ms = 0
    next_beat_ms = 0
    r_ms = 0 if warm else g_ms + rtt_ms + open_ms  # first read time
    while t_ms < end_ms:
        if t_ms >= next_beat_ms:
            cap.set_anchor(float(t_ms + g_ms), (t_ms + g_ms) / 1000.0)  # pos observed at call end
            next_beat_ms = t_ms + 500
        if t_ms >= r_ms:
            idx = cap.block_index_for_read()  # D-607: +1 per read from the snap basis
            if idx is not None:
                cap.ingest_block_index([0.5, 0.5] * 50, idx, 2)
        t_ms += 100
    idxs = sorted(k for k, _ in cap.samples_since(-1))
    return idxs


def test_d527_warm_capture_covers_leading_blocks_over_250_block_play():
    # D-527 acceptance (D-607 frame-count mapping): uninterrupted play over 250 blocks
    # with a warm capture stream -> >= 95% coverage, no gap inside the captured range and
    # the first captured index at the first snap basis, for slow (100..500 ms) get_state
    for g_ms in (100, 300, 500):
        idxs = _d527_simulate_play(250, g_ms, warm=True)
        assert len(idxs) >= 0.95 * 250, f"g={g_ms}: coverage {len(idxs)}/250"
        assert idxs[0] == max(0, (g_ms - 50) // 100), f"g={g_ms}: first captured index must be the snap basis: {idxs[0]}"
        assert idxs == list(range(idxs[0], idxs[-1] + 1)), f"g={g_ms}: gap inside captured indices: {idxs}"


def test_d527_cold_start_contrast_loses_only_the_open_window():
    # Contrast that makes the acceptance test discriminate: with a COLD stream (pre-D-527
    # behavior - stream opened at the record request) the reads start g+rtt+open ms late,
    # so exactly that many leading blocks are never read; what IS read stays gapless
    for g_ms in (100, 300, 500):
        warm_idxs = _d527_simulate_play(250, g_ms, warm=True)
        cold_idxs = _d527_simulate_play(250, g_ms, warm=False)
        r_ms = g_ms + 50 + 200  # first cold read time
        expected_cold = (24900 - r_ms) // 100 + 1
        assert len(cold_idxs) == expected_cold, f"g={g_ms}: cold capture must lose exactly the open window: {len(cold_idxs)} vs {expected_cold}"
        assert len(warm_idxs) == 250 and len(cold_idxs) < len(warm_idxs), "cold start demonstrably loses the leading blocks (pre-fix behavior)"
        assert cold_idxs == list(range(cold_idxs[0], cold_idxs[-1] + 1)), "cold start stays gapless too (D-607)"


async def test_d527_capture_started_at_play_start_leading_samples_sent_on_request():
    # Heartbeat level: the capture stream is started at the first PLAYING beat (before any
    # record request); samples buffered since play start (leading blocks) are transported
    # from the first beat AFTER the request, and only then
    clock = FakeClock()
    cap = StubCapture()
    cap.pending = {0: [0.5, 0.5], 1: [0.6, 0.6], 2: [0.7, 0.7]}  # buffered by the warm capture since play start
    sends = []
    req = {"spotify_track_id": "t1", "duration_ms": 10000}
    responses = [
        {"ok": True, "waveform_record_requested": req},
        {"ok": True, "waveform_ack": 1, "waveform_record_requested": req},
        {"ok": True, "waveform_record_requested": req},
    ]
    await _drive(clock, sends, responses, cap, max_beats=3)
    assert cap.started is True  # D-527: started at the first playing beat, before/with the request
    # D-591: no request gate anymore - the leading blocks go out on the FIRST beat already
    assert sends[0]["waveform_samples"] == [[0, [0.5, 0.5]], [1, [0.6, 0.6]], [2, [0.7, 0.7]]]
    assert sends[1]["waveform_samples"] == [[0, [0.5, 0.5]], [1, [0.6, 0.6]], [2, [0.7, 0.7]]]  # leading blocks transported while playing
    assert sends[2]["waveform_samples"] == [[2, [0.7, 0.7]]]  # ack 1 (inclusive) applied -> only block 2 left
    assert cap.pending == {2: [0.7, 0.7]}


async def test_heartbeat_sets_anchor_per_beat_and_invalidates_on_key_change():
    # D-501: the heartbeat loop sets the capture anchor after every get_state with a
    # position and invalidates it on a playing/track (key) change
    clock = FakeClock()
    cap = StubCapture()
    sends = []

    class FlipControl:
        def get_state(self):
            if clock.t < 1001.5:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": int((clock.t - 1000) * 1000)}
            return {"playing": True, "title": "B", "artist": "Y", "position_ms": 0}

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback})
        return {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), FlipControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 4:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    assert len(sends) >= 4
    assert len(cap.anchors) >= 3, "anchor set after each beat with a position"
    assert cap.anchors[0][0] == 0  # first beat: position 0
    assert any(a[0] == 1000 for a in cap.anchors), "position advances with the beats"
    assert cap.invalidated >= 1, "anchor invalidated on the track change A -> B"
    assert cap.anchors[-1][0] == 0, "fresh anchor from the new track's first position"


async def test_adaptive_heartbeat_interval_d502():
    # D-502: 0.5 s while playing AND recording requested, the configured interval while
    # playing, 5 s when idle; immediate beats on state changes stay
    clock = FakeClock()
    cap = StubCapture()
    sends = []
    req = {"spotify_track_id": "t1", "duration_ms": 10000}
    responses = [{"ok": True, "waveform_record_requested": req}] * 6 + [{"ok": True}] * 10

    class Ctrl:
        def get_state(self):
            playing = clock.t < 1004.6  # idle from 1004.6 on
            return {"playing": playing, "title": "T", "artist": "A", "position_ms": 1000}

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append(clock.t)
        return responses[min(len(sends) - 1, len(responses) - 1)]

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), Ctrl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(20000):
            if len(sends) >= 10:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    assert len(sends) >= 10, f"expected 10 beats, got {len(sends)} at {sends}"
    gaps = [sends[i + 1] - sends[i] for i in range(len(sends) - 1)]
    # beats 2..7: playing + recording requested -> 0.5 s
    assert all(abs(g - 0.5) < 1e-9 for g in gaps[1:6]), f"recording beats must be 0.5 s apart: {gaps}"
    # beat 7 -> 8: playing without recording request -> configured 1.0 s
    assert abs(gaps[6] - 1.0) < 1e-9, f"playing beats must use the configured interval: {gaps}"
    # last gap: idle -> 5 s (the immediate beat on the playing flip sits in between)
    assert abs(gaps[-1] - 5.0) < 1e-9, f"idle beats must be 5 s apart: {gaps}"


async def test_adaptive_heartbeat_configured_interval_replaces_playing_stage():
    # D-502 backwards compatibility: a configured heartbeat_interval_sec replaces the
    # 1 s playing stage (recording 0.5 s and idle 5 s stay fixed)
    clock = FakeClock()
    cap = StubCapture()
    sends = []

    class Cfg(FakeConfig):
        heartbeat_interval_sec = 2.0

    class Ctrl:
        def get_state(self):
            return {"playing": True, "title": "T", "artist": "A", "position_ms": 1000}

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append(clock.t)
        return {"ok": True}  # no recording request

    task = asyncio.ensure_future(
        heartbeat_loop(Cfg(), Ctrl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 4:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    gaps = [sends[i + 1] - sends[i] for i in range(len(sends) - 1)]
    assert all(abs(g - 2.0) < 1e-9 for g in gaps), f"configured interval must drive the playing stage: {gaps}"


# --- D-507: waveform gaps at fixed intervals (anchor ts before get_state, no seek-snap) ---


def test_anchor_seek_snap_threshold_d507():
    # D-507b: a new anchor position deviating by more than ANCHOR_SEEK_SNAP_MS from the
    # extrapolated one is a seek and snaps the mapping from the next block on; a smaller
    # deviation keeps the existing anchor (jitter must not move the mapping)
    cap = WaveformCapture(monotonic=lambda: 100.0)
    cap.set_anchor(1000, 100.0)  # snap: basis 9
    cap.set_anchor(1200, 100.4)  # extrapolated = 1400, deviation 200 <= 500 -> keep old anchor/basis
    assert cap.block_index_for_read() == 9  # D-607: old basis, +1 per read (old anchor kept)
    cap.set_anchor(2600, 100.6)  # extrapolated = 1600, deviation 1000 > 500 -> seek snap forward
    assert cap.block_index_for_read() == 25  # new basis (2600 - 50) // 100 = 25
    cap.set_anchor(500, 100.8)  # extrapolated = 2800, deviation 2300 > 500 -> seek snap back
    assert cap.block_index_for_read() == 4  # new basis (500 - 50) // 100 = 4
    # dedup still prevents rewriting old indices after the seeks
    cap.ingest_block_index([0.9, 0.9] * 50, 25, 2)
    cap.set_anchor(3000, 101.0)  # seek forward again, basis 29
    assert cap.ingest_block_index([0.2, 0.2] * 50, 25, 2) is None


def test_varying_get_state_latency_full_coverage_d507():
    # D-507a acceptance: get_state latency varies 100..500 ms (Linux subprocess chain);
    # the anchor timestamp is taken AFTER get_state completes, so the interpolated block
    # indices must cover >= 95% of 0..N exactly once with no gap inside
    latencies_ms = [100, 250, 500, 180, 400]
    n_blocks = 600  # 60 s of audio, one 100 ms block per step
    t_ms = 0
    next_beat_ms = 0
    beat = 0
    cap = WaveformCapture(monotonic=lambda: t_ms / 1000.0)
    for _i in range(n_blocks):
        if t_ms >= next_beat_ms:
            lat = latencies_ms[beat % len(latencies_ms)]
            beat += 1
            pos = t_ms + lat  # playback advanced in real time while get_state ran
            cap.set_anchor(pos, (t_ms + lat) / 1000.0)  # D-507a: timestamp AFTER get_state
            next_beat_ms = t_ms + 500
        t_ms += 100  # one 100 ms block read completes
        idx = cap.block_index_for_read()  # D-607: frame-count based, +1 per read
        if idx is not None:
            cap.ingest_block_index([0.5, 0.5] * 50, idx, 2)
    idxs = sorted(k for k, _ in cap.samples_since(-1))
    assert idxs and idxs == list(range(0, idxs[-1] + 1)), f"gap inside the captured indices: {idxs[:20]}..."
    assert len(idxs) >= 0.95 * n_blocks, f"coverage too low: {len(idxs)}/{n_blocks}"
    # contrast: pre-fix (timestamp BEFORE the slow get_state, anchor always replaced)
    # runs the mapping ahead by the get_state latency and skips indices at every beat
    old_written = set()
    t_ms = 0
    next_beat_ms = 0
    beat = 0
    anchor = None
    for _i in range(n_blocks):
        if t_ms >= next_beat_ms:
            lat = latencies_ms[beat % len(latencies_ms)]
            beat += 1
            anchor = (float(t_ms + lat), float(t_ms))  # pre-fix: ts from before get_state
            next_beat_ms = t_ms + 500
        t_ms += 100
        if anchor is not None:
            pos, ts = anchor
            interp_ms = pos + (t_ms - ts) - BLOCK_MS * 0.5
            old_written.add(max(0, int(interp_ms // BLOCK_MS)))
    old_max = max(old_written)
    old_cov = len(old_written) / (old_max + 1)
    assert old_cov < 0.95, f"pre-fix simulation must fail the acceptance (test does not discriminate): {old_cov}"


async def test_heartbeat_anchor_timestamp_taken_after_get_state_d507():
    # D-507a at loop level: get_state advances the clock (subprocess latency) - the
    # anchor timestamp passed to set_anchor must be the post-get_state time, never the
    # loop-iteration start taken before the call
    clock = FakeClock()
    cap = StubCapture()
    sends = []

    class SlowControl:
        def get_state(self):
            clock.t += 0.3  # Linux subprocess chain latency
            return {"playing": True, "title": "T", "artist": "A", "position_ms": int((clock.t - 1000) * 1000)}

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append(clock.t)
        return {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), SlowControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 4:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    assert len(cap.anchors) >= 3
    # every anchor ts must be >= 1000.3 (first get_state already advanced the clock by
    # 0.3 s) - the pre-fix loop would have passed 1000.0 for the first anchor
    assert all(ts >= 1000.3 - 1e-9 for _, ts in cap.anchors), f"anchor ts must be post-get_state: {cap.anchors}"
    assert cap.anchors[0][1] >= 1000.3 - 1e-9


async def test_heartbeat_anchor_refreshed_even_during_slow_heavy_beats_d507():
    # D-507c: a slow devices.list_devices() on heavy beats (every 30th) must not starve
    # the anchor refresh - the loop sets a fresh post-get_state anchor on every iteration
    clock = FakeClock()
    cap = StubCapture()
    sends = []

    class SlowDevices:
        def list_devices(self):
            clock.t += 0.4  # heavy payload build is slow but must not block the anchor
            return [{"id": "d1", "name": "Spk", "is_default": True}]

    class Ctrl:
        def get_state(self):
            clock.t += 0.2
            return {"playing": True, "title": "T", "artist": "A", "position_ms": int((clock.t - 1000) * 1000)}

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "include_heavy": include_heavy})
        return {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), Ctrl(), SlowDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(20000):
            if len(sends) >= 3:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    assert sends[0]["include_heavy"] is True  # beat 0 is a heavy (30-cadence) beat with slow list_devices
    assert len(cap.anchors) >= len(sends), "anchor refreshed on every loop iteration, heavy beats included"
    # anchor timestamps are strictly post-get_state and non-decreasing
    tss = [ts for _, ts in cap.anchors]
    assert all(b >= a - 1e-9 for a, b in zip(tss, tss[1:]))
    assert tss[0] >= 1000.2 - 1e-9


async def test_d524_track_change_beat_carries_final_analysis():
    """D-524: the beat that observes the track change transports the previous track's
    END values (final_analysis, recomputed from the full accumulation) BEFORE
    reset_analysis() discards it - and only evaluated values, never PCM/spectra."""
    clock = FakeClock()
    cap = StubCapture()
    cap.final_values = {"track_key": 9, "track_mode": 0, "bpm": 128.5}

    def final_analysis(self):
        return dict(self.final_values)

    cap.final_analysis = final_analysis.__get__(cap)
    sends = []

    class FlipControl:
        def get_state(self):
            if clock.t < 1001.0:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": int((clock.t - 1000) * 1000)}
            return {"playing": True, "title": "B", "artist": "Y", "position_ms": 0}

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback, **kwargs})
        return {"ok": True, "waveform_record_requested": {"spotify_track_id": "t", "duration_ms": 10000}}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), FlipControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(20000):
            if any("final_analysis" in s for s in sends):
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    fa_beats = [s for s in sends if "final_analysis" in s]
    assert fa_beats, "D-524: the change beat must carry final_analysis"
    assert fa_beats[0]["final_analysis"] == {"track_key": 9, "track_mode": 0, "bpm": 128.5}
    assert fa_beats[0]["playback"]["title"] == "B"  # sent with the NEW track's beat
    assert cap.analysis_resets >= 1  # reset happened (after capturing the final values)
    # later beats of the new track do not carry final_analysis anymore
    later = [s for s in sends[sends.index(fa_beats[0]) + 1:]]
    assert all("final_analysis" not in s for s in later)


async def test_d525_heartbeat_measures_and_sends_get_state_ms():
    """D-525: the loop measures the control.get_state() duration and every beat carries
    get_state_ms, so the backend can cover the whole daemon-observation -> display chain."""
    clock = FakeClock()
    cap = StubCapture()
    sends = []

    class SlowControl:
        def get_state(self):
            import time as _t

            clock.t += 0.4  # fake monotonic advance (loop pacing)
            _t.sleep(0.05)  # real 50 ms "MPRIS subprocess chain" -> measured get_state_ms
            return {"playing": True, "title": "T", "artist": "A", "position_ms": 1000}

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append(kwargs)
        return {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), SlowControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 2:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    assert len(sends) >= 2
    # every beat carries the MEASURED wall-clock get_state() duration (~50 ms here)
    assert all("get_state_ms" in s and isinstance(s["get_state_ms"], (int, float)) and s["get_state_ms"] >= 30.0 for s in sends), [s.get("get_state_ms") for s in sends]


# --- D-538: output latency compensation of the block mapping ---


def test_d538_default_zero_latency_keeps_d501_mapping_unchanged():
    cap = WaveformCapture(monotonic=lambda: 100.0)
    assert cap.output_latency_ms() == 0.0
    cap.set_anchor(1000, 100.0)  # snap: basis (1000 - 0 - 50) // 100 = 9
    assert cap.block_index_for_read() == 9
    assert cap.block_index_for_read() == 10


def test_d538_latency_shifts_block_indices_left_by_latency():
    cap = WaveformCapture(monotonic=lambda: 100.0)
    cap.set_output_latency_ms(300.0)
    assert cap.output_latency_ms() == 300.0
    cap.set_anchor(1000, 100.0)  # snap: basis (1000 - 300 - 50) // 100 = 6 (D-607: latency applies at the snap)
    assert cap.block_index_for_read() == 6
    assert cap.block_index_for_read() == 7
    # a latency change mid-stream does NOT move the running index - it applies at the next snap
    cap.set_output_latency_ms(0.0)
    assert cap.block_index_for_read() == 8
    cap.set_anchor(2600, 100.5)  # extrapolated 1500, deviation 1100 > 500 -> snap with the new latency: basis (2600-50)//100 = 25
    assert cap.block_index_for_read() == 25


def test_d538_set_output_latency_ms_tracks_value_and_ignores_invalid():
    cap = WaveformCapture(monotonic=lambda: 100.0)
    cap.set_output_latency_ms(341.33)
    assert cap.output_latency_ms() == pytest.approx(341.33)
    cap.set_output_latency_ms(-50)  # negative clamps to 0
    assert cap.output_latency_ms() == 0.0
    cap.set_output_latency_ms(123.0)
    cap.set_output_latency_ms("bogus")  # invalid -> unchanged
    assert cap.output_latency_ms() == 123.0
    cap.set_output_latency_ms(None)  # invalid -> unchanged
    assert cap.output_latency_ms() == 123.0


def test_d538_latency_underflow_stays_block_zero():
    cap = WaveformCapture(monotonic=lambda: 100.0)
    cap.set_output_latency_ms(5000.0)
    cap.set_anchor(100, 100.0)  # basis (100 - 5000 - 50) // 100 is negative -> clamped to 0
    assert cap.block_index_for_read() == 0


def test_d538_initial_output_latency_injectable():
    cap = WaveformCapture(monotonic=lambda: 100.0, output_latency_ms=200.0)
    assert cap.output_latency_ms() == 200.0
    cap.set_anchor(1000, 100.0)  # basis (1000 - 200 - 50) // 100 = 7 (default 0 would give 9)
    assert cap.block_index_for_read() == 7


# --- D-569: per-block feature flags in the capture + heartbeat transport ---


def test_d569_capture_collects_flags_and_acks_with_samples():
    """D-569: _feed_analysis stores detected flags per block index (first write wins),
    flags_since returns them above the ack, ack() deletes them with the samples, and
    reset_analysis clears the pending flags (track change)."""
    cap = WaveformCapture(control=None)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "x"})
    # inject flags directly into the accumulator path via a stub
    cap._acc._feature_flags = {10: ["zaag"], 12: ["triplet_kick", "zaag"]}
    block = cap._sample_rate // 10
    cap._feed_analysis(np.zeros(block), 2, block_idx=10)
    cap._feed_analysis(np.zeros(block), 2, block_idx=11)
    cap._feed_analysis(np.zeros(block), 2, block_idx=12)
    assert cap._drain_analysis_queue() == 3  # D-608: queued blocks are processed by the worker
    # detection only runs every FEATURE_STRIDE_BLOCKS-th block; emulate by direct take
    cap._acc._feature_flags = {15: ["metal_wall"]}
    cap._feed_analysis(np.zeros(block), 2, block_idx=15)
    assert cap._drain_analysis_queue() == 1
    assert cap.flags_since(-1) == [[10, ["zaag"]], [12, ["triplet_kick", "zaag"]], [15, ["metal_wall"]]]
    assert cap.flags_since(12) == [[15, ["metal_wall"]]]
    cap.ack(12)
    assert cap.flags_since(-1) == [[15, ["metal_wall"]]]
    cap.reset_analysis()
    assert cap.flags_since(-1) == []


def test_d569_capture_flags_first_write_wins():
    """D-569: a re-detected block index never overwrites the pending flags (dedup)."""
    cap = WaveformCapture(control=None)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "x"})
    cap._acc._feature_flags = {7: ["zaag"]}
    block = cap._sample_rate // 10
    cap._feed_analysis(np.zeros(block), 2, block_idx=7)
    cap._drain_analysis_queue()  # D-608: the first flag set is taken with the first block
    cap._acc._feature_flags = {7: ["metal_wall"]}
    cap._feed_analysis(np.zeros(block), 2, block_idx=7)
    cap._drain_analysis_queue()
    assert cap.flags_since(-1) == [[7, ["zaag"]]]


# --- D-608: librosa analysis on its own worker thread ---


def test_d608_feed_enqueues_and_worker_processes_without_blocking_read_loop():
    # D-608: _feed_analysis only enqueues (returns immediately); the worker thread
    # processes the queue - the read loop never waits for librosa
    cap = WaveformCapture(control=None, analysis_min_sec=0.5, analysis_interval_sec=0.2)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "x"})
    block = cap._sample_rate // 10
    import time as _time

    t0 = _time.monotonic()
    for i in range(5):
        cap._feed_analysis(np.zeros(block), 2, block_idx=i)
    assert _time.monotonic() - t0 < 0.5, "enqueue must not run librosa inline"
    assert cap._drain_analysis_queue() == 5
    # not active -> nothing is enqueued at all
    cap.set_requested(False)
    cap._feed_analysis(np.zeros(block), 2, block_idx=99)
    assert cap._drain_analysis_queue() == 0


def test_d608_worker_thread_processes_queue_and_survives_item_exception(caplog):
    # D-608: the worker thread consumes queued blocks; an item raising inside the worker
    # is logged and skipped - the worker (and the capture thread) keep running
    import threading as _threading
    import time as _time

    cap = WaveformCapture(control=None, analysis_min_sec=0.5, analysis_interval_sec=0.2)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "x"})
    cap._stop.clear()
    worker = _threading.Thread(target=cap._analysis_worker, daemon=True)
    worker.start()
    block = cap._sample_rate // 10

    calls = []

    def boom(item):
        calls.append(item)
        if len(calls) == 1:
            raise RuntimeError("simulated librosa failure")

    orig = cap._process_analysis_item
    cap._process_analysis_item = boom
    cap._feed_analysis(np.zeros(block), 2, block_idx=1)
    cap._feed_analysis(np.zeros(block), 2, block_idx=2)
    with caplog.at_level(logging.WARNING):
        deadline = _time.monotonic() + 5
        while len(calls) < 2 and _time.monotonic() < deadline:
            _time.sleep(0.02)
    assert len(calls) == 2, "both items were consumed despite the first one raising"
    assert any("analysis item failed" in r.getMessage() for r in caplog.records)
    cap._process_analysis_item = orig
    assert worker.is_alive()  # the worker survived the exception
    cap._stop.set()
    worker.join(timeout=2)


def test_d608_worker_exception_does_not_stop_capture_thread(monkeypatch):
    # D-608: an exception inside the analysis worker must not affect the capture read
    # loop - different threads; the capture keeps ingesting blocks
    class _Clock:
        t = 0.0

        def monotonic(self):
            return self.t

    clock = _Clock()
    blocks = [[0.8] * (BLOCK_FRAMES * 2) for _ in range(3)]
    stream = _BurstStream(clock, blocks, read_advance=0.1)

    cap = WaveformCapture(monotonic=clock.monotonic)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 500})
    cap.set_anchor(500, clock.t)

    def boom(item):
        raise RuntimeError("analysis blew up")

    cap._process_analysis_item = boom
    monkeypatch.setattr(cap, "_open_stream", lambda: stream)
    cap._run()  # ingests 3 blocks; the analysis worker path is broken but _run must not care
    assert [s[0] for s in cap.samples_since(-1)] == [4, 5, 6]
    assert cap._analysis_queue.qsize() == 3  # the read loop only enqueued, never blocked/raised


# --- D-613 (P7): capture thread auto-restart after a crash ---


def test_d613_capture_thread_auto_restarts_after_crash(monkeypatch, caplog):
    # D-613: an exception in the capture loop must NOT kill the thread until the next
    # play start - the supervisor restarts it automatically and logs the restart
    import time as _time

    cap = WaveformCapture(monotonic=lambda: 0.0, restart_delay_sec=0.01)
    calls = []

    def flaky_run():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("simulated capture crash")
        # later runs: defined no-loopback state, return immediately
        cap.loopback_available = False

    monkeypatch.setattr(cap, "_run", flaky_run)
    with caplog.at_level(logging.WARNING):
        cap.ensure_started()
        deadline = _time.monotonic() + 5
        while len(calls) < 3 and _time.monotonic() < deadline:
            _time.sleep(0.02)
        cap._stop.set()
        if cap._thread is not None:
            cap._thread.join(timeout=2)
    assert len(calls) >= 3, "the supervisor must have restarted the crashed capture thread"
    assert any("auto-restarting" in r.getMessage() for r in caplog.records)


def test_d613_capture_thread_restarts_after_stream_end(monkeypatch, caplog):
    # D-613: a stream that ends (EOF -> _run returns) also triggers an auto-restart
    import time as _time

    class _Clock:
        t = 0.0

        def monotonic(self):
            return self.t

    clock = _Clock()
    runs = []

    class EndStream:
        channels = 2

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, frames):
            raise RuntimeError("stream ended")

    def fake_open():
        runs.append(1)
        return EndStream()

    cap = WaveformCapture(monotonic=clock.monotonic, restart_delay_sec=0.01)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 0})
    monkeypatch.setattr(cap, "_open_stream", fake_open)
    with caplog.at_level(logging.INFO):
        cap.ensure_started()
        deadline = _time.monotonic() + 5
        while len(runs) < 2 and _time.monotonic() < deadline:
            _time.sleep(0.02)
        cap._stop.set()
        if cap._thread is not None:
            cap._thread.join(timeout=2)
    assert len(runs) >= 2, "stream end must trigger an auto-restart, not a dead thread"
    assert any("auto-restarting" in r.getMessage() for r in caplog.records)


# --- D-629: atomic prev-split + anchor drop on a track change (manual skip race) ---


def test_d629_atomic_prev_split_also_drops_anchor():
    # D-629: the split and the anchor drop happen under ONE lock - after
    # take_pending_as_prev_and_invalidate() no block can be ingested with the old anchor
    # anymore (block_index_for_read returns None while the anchor is gone), so a block of
    # the NEW track can never keep an old-track index and be transported as its sample
    cap = WaveformCapture()
    cap.set_anchor(180000, monotonic_ts=1000.0)  # old track anchor (~block 1799)
    assert cap.block_index_for_read() is not None  # mapped with the old anchor
    cap.ingest_block_index([0.1, 0.1], 1800, 2)
    cap.take_pending_as_prev_and_invalidate()
    assert cap.prev_samples() == [[1800, [0.1, 0.1]]]  # old tail moved to the prev buffer
    assert cap.samples_since(-1) == []  # pending empty
    assert cap.block_index_for_read() is None  # anchor gone -> reads discarded (defined)
    assert cap.samples_since(-1) == []  # nothing new ingested with a stale anchor
    # the next beat sets the new anchor and the mapping resumes from the new basis
    cap.set_anchor(100, monotonic_ts=1100.0)
    assert cap.block_index_for_read() == 0  # new track starts at block 0


async def test_d629_loop_uses_atomic_split_when_capture_provides_it():
    # D-629: the heartbeat loop prefers take_pending_as_prev_and_invalidate() over the
    # separate take_pending_as_prev() + invalidate_anchor() pair when the capture offers
    # the atomic variant (closes the manual-skip race in the loop)
    from daemon.heartbeat import heartbeat_loop

    clock = FakeClock()

    class FlipControl:
        def get_state(self):
            if clock.t < 1001.5:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": 180000}
            return {"playing": True, "title": "B", "artist": "Y", "position_ms": 500}

    class AtomicStub(StubCapture):
        def take_pending_as_prev_and_invalidate(self):
            self.calls = getattr(self, "calls", []) + ["take_pending_as_prev_and_invalidate"]
            self.prev = dict(self.pending)
            self.pending.clear()
            self.invalidated += 1

    cap = AtomicStub()
    cap.pending = {1800: [0.9, 0.9]}
    sends = []

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback, **kwargs})
        return {"ok": True, "waveform_record_requested": {"spotify_track_id": "A", "duration_ms": 200000}}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), FlipControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 6:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    # the change beat used the atomic split (not the non-atomic take_pending_as_prev pair)
    calls = getattr(cap, "calls", [])
    assert "take_pending_as_prev_and_invalidate" in calls
    assert "take_pending_as_prev" not in calls
    change_beat = next(s for s in sends if s["playback"] and s["playback"].get("title") == "B")
    assert change_beat["waveform_samples_prev"] == [[1800, [0.9, 0.9]]]
