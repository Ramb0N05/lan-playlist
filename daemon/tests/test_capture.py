"""D-471 tests: loopback capture mapping (RMS per second, progress_ms -> second index,
seek handling, ack dedup) and the heartbeat transport of waveform_samples /
waveform_ack / waveform_record_requested.

No real audio device and no real Spotify API anywhere (S-03): synthetic buffers
against the pure mapping functions, the heartbeat loop is driven with injected
send/sleep/monotonic and a stub capture.
"""

from __future__ import annotations

import asyncio

import pytest

from daemon.capture import WaveformCapture, rms_value, second_index_for
from daemon.heartbeat import build_payload, heartbeat_loop


# --- pure mapping: synthetic audio buffer, no audio device ---


def test_rms_value_synthetic_buffer():
    assert rms_value([0.5] * 100) == pytest.approx(0.5)
    assert rms_value([]) == 0.0
    assert rms_value(None) == 0.0
    assert rms_value([0.0, 0.0, 0.0, 1.0]) == pytest.approx(0.5)
    assert rms_value([2.0] * 8) == 1.0  # clamped, never above 1


def test_second_index_for_progress_ms_mapping():
    assert second_index_for(0) == 0
    assert second_index_for(999) == 0
    assert second_index_for(1000) == 1
    assert second_index_for(61500) == 61
    assert second_index_for(None) == 0
    assert second_index_for("bogus") == 0


def test_ingest_block_maps_via_progress_ms_no_double_bucket():
    cap = WaveformCapture()
    assert cap.ingest_block([0.5] * 100, 0) == pytest.approx(0.5)  # second 0
    assert cap.ingest_block([0.9] * 100, 500) is None  # same second bucket -> no double write
    assert cap.samples_since(-1) == [[0, pytest.approx(0.5)]]
    assert cap.ingest_block([0.9] * 100, 1000) == pytest.approx(0.9)  # second 1


def test_ingest_block_seek_back_does_not_overwrite():
    cap = WaveformCapture()
    cap.ingest_block([0.8] * 100, 5000)  # second 5
    assert cap.ingest_block([0.1] * 100, 2000) == pytest.approx(0.1)  # second 2 is a new bucket
    assert cap.ingest_block([0.1] * 100, 5000) is None  # seek back to second 5 -> keeps 0.8
    assert cap.samples_since(-1) == [[2, pytest.approx(0.1)], [5, pytest.approx(0.8)]]


def test_samples_since_and_ack_dedup():
    cap = WaveformCapture()
    for i in range(5):
        cap.ingest_block([0.1 * (i + 1)] * 10, i * 1000)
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

    def sync_playback(self, playback):
        self.playback = playback

    def set_requested(self, requested):
        self.requested = requested

    def ensure_started(self):
        self.started = True

    def samples_since(self, ack_max):
        return [[k, self.pending[k]] for k in sorted(self.pending) if k > ack_max]

    def ack(self, max_idx):
        for k in [k for k in self.pending if k <= max_idx]:
            del self.pending[k]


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
    cap.pending = {0: 0.5, 1: 0.7, 2: 0.6}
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
    assert "waveform_samples" in sends[0] and sends[0]["waveform_samples"] == [[0, 0.5], [1, 0.7], [2, 0.6]]
    assert sends[1]["waveform_samples"] == [[0, 0.5], [1, 0.7], [2, 0.6]]  # not yet acked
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
    cap.pending = {0: 0.5, 1: 0.7, 2: 0.9}
    sends = []
    req = {"spotify_track_id": "t1", "duration_ms": 10000}
    responses = [
        {"ok": True, "waveform_record_requested": req},
        {"ok": True, "waveform_record_requested": req},  # no ack yet
        {"ok": True, "waveform_ack": 1, "waveform_record_requested": req},
        {"ok": True, "waveform_record_requested": req},
    ]
    await _drive(clock, sends, responses, cap, max_beats=4)
    assert sends[1]["waveform_samples"] == [[0, 0.5], [1, 0.7], [2, 0.9]]  # resend until acked
    assert sends[2]["waveform_samples"] == [[0, 0.5], [1, 0.7], [2, 0.9]]  # ack of beat 2 arrives with its response
    assert sends[3]["waveform_samples"] == [[2, 0.9]]  # only unacked samples afterwards
    assert cap.pending == {2: 0.9}


def test_build_payload_waveform_fields():
    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False,
                            playback={"playing": True, "title": "T"}, waveform_samples=[[0, 0.5]])
    assert payload["waveform_samples"] == [[0, 0.5]]
    assert "loopback_available" not in payload  # heavy-only
    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False,
                            playback={"playing": True, "title": "T"}, waveform_samples=[])
    assert "waveform_samples" not in payload  # empty -> field omitted entirely
    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=True,
                            playback={"playing": True, "title": "T"}, loopback_available=False)
    assert payload["loopback_available"] is False
