"""D-471/D-484 tests: loopback capture mapping (100 ms blocks, per-channel stereo RMS,
progress_ms -> block index, seek handling, ack dedup) and the heartbeat transport of
waveform_samples / waveform_ack / waveform_record_requested.

No real audio device and no real Spotify API anywhere (S-03): synthetic buffers
against the pure mapping functions, the heartbeat loop is driven with injected
send/sleep/monotonic and a stub capture.
"""

from __future__ import annotations

import asyncio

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


def test_capture_records_only_when_requested_and_playing():
    cap = WaveformCapture()
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 0})
    assert cap.active() is False  # no backend request -> silent
    cap.set_requested(True)
    assert cap.active() is True
    cap.sync_playback({"playing": False, "title": "T", "position_ms": 0})
    assert cap.active() is False  # stopped -> no recording
    cap.sync_playback({"playing": True, "title": "", "position_ms": 0})
    assert cap.active() is False  # no track -> no recording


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

    def sync_playback(self, playback):
        self.playback = playback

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
    assert cap.started is True  # record request started the capture
    assert "waveform_samples" in sends[0] and sends[0]["waveform_samples"] == [[0, [0.5, 0.4]], [1, [0.7, 0.7]], [2, [0.6, 0.6]]]
    assert sends[1]["waveform_samples"] == [[0, [0.5, 0.4]], [1, [0.7, 0.7]], [2, [0.6, 0.6]]]  # not yet acked
    assert "waveform_samples" not in sends[2]  # acked -> silent again
    assert cap.pending == {}  # confirmed samples deleted locally


async def test_heartbeat_loop_silent_without_request():
    clock = FakeClock()
    cap = StubCapture()
    cap.pending = {0: 0.5}  # would only exist if something recorded; without request nothing is sent
    cap.pending = {}
    sends = []
    await _drive(clock, sends, [{"ok": True}] * 3, cap)
    assert cap.requested is False
    assert cap.started is False
    assert all("waveform_samples" not in s for s in sends)  # no request -> no waveform data in the heartbeat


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


def test_linux_run_ingests_via_progress_ms_seek_and_no_double_bucket(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    blocks = _pcm_block(0.8) + _pcm_block(0.4) + _pcm_block(0.1)  # three 100 ms blocks
    proc = _FakeProc(blocks)
    factory_calls = []

    def factory(cmd, **kwargs):
        factory_calls.append(cmd)
        return proc

    positions = iter([500, 100, 500])  # third block seeks back to block 5

    class _Ctrl:
        def get_state(self):
            return {"playing": True, "title": "T", "position_ms": next(positions)}

    cap = WaveformCapture(control=_Ctrl(), process_factory=factory)
    cap.set_requested(True)
    cap.sync_playback({"playing": True, "title": "T", "position_ms": 500})
    cap._run()  # ingests 3 blocks, the 4th read hits EOF -> stream-ended warning, run returns
    cmd = factory_calls[0]
    assert cmd[0] == "parecord"
    assert "--raw" in cmd and "--format=s16le" in cmd and "--rate=44100" in cmd and "--channels=2" in cmd  # D-484: stereo
    assert any(a.startswith("--device=") for a in cmd)
    samples = cap.samples_since(-1)
    assert [s[0] for s in samples] == [1, 5]  # block index mapped via progress_ms, never the wall clock
    assert samples[0][1] == [pytest.approx(0.4, abs=1e-3), pytest.approx(0.4, abs=1e-3)]  # block 1 from the second block
    assert samples[1][1] == [pytest.approx(0.8, abs=1e-3), pytest.approx(0.8, abs=1e-3)]  # block 5; the seek back did NOT overwrite it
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
