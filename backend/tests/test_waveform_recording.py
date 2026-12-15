"""D-472 tests: daemon-recorded waveform storage, heartbeat protocol (waveform_samples /
waveform_ack / waveform_record_requested), finalization and the live status fields.

No real Spotify call anywhere (S-03); the daemon is simulated by calling the
heartbeat route directly with a waveform_samples payload.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models import Event, PlaybackDevice, Song, TrackWaveformRecording
from app.routes import device as device_routes
from app.routes import public as public_routes
from app.services import waveform_recording as wr
from app.services.playback import hash_token
from app.timeutil import to_iso


def _daemon_mode(monkeypatch):
    """Switch the routes under test to waveform_source mode 'daemon'."""
    fake = lambda: SimpleNamespace(waveform_source="daemon")
    monkeypatch.setattr("app.routes.device.get_settings", fake)
    monkeypatch.setattr("app.routes.public.get_settings", fake)


def _api_mode(monkeypatch):
    fake = lambda: SimpleNamespace(waveform_source="api")
    monkeypatch.setattr("app.routes.device.get_settings", fake)
    monkeypatch.setattr("app.routes.public.get_settings", fake)


@pytest.fixture()
def song(db, event):
    s = Song(event_id=event.id, spotify_track_id="trk-rec", title="Testlied", artist="Künstler",
             duration_ms=10000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
             position_in_playlist=1)
    db.add(s)
    db.commit()
    return s


@pytest.fixture()
def device(db):
    d = PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(datetime.now(timezone.utc)),
                       spotify_process_status="running", last_report_json=None, restart_on_exit=1,
                       listener_address="192.168.1.5:9753", created_at=to_iso(datetime.now(timezone.utc)))
    db.add(d)
    db.commit()
    return d


def _beat(playback, samples=None):
    payload = {
        "spotify_process_status": "running",
        "playback": playback,
        "audio_devices": [{"id": "d1", "name": "Spk", "is_default": True}],
        "default_device": "d1",
    }
    if samples is not None:
        payload["waveform_samples"] = samples
    return payload


PLAYING = {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 3000}


# --- merge logic ---


def test_merge_samples_creates_growing_row(db, event, song):
    ack = wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, 0.5], [1, 0.7], [2, 0.6]])
    db.commit()
    assert ack == 2
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "growing"
    assert wr.recording_values(row) == [0.5, 0.7, 0.6]


def test_merge_seek_back_keeps_existing_values(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[5, 0.9], [6, 0.8]])
    # seek back to second 5 with a different (wrong) value: must NOT overwrite
    ack = wr.merge_samples(db, event.id, "trk-rec", 10000, [[5, 0.1]])
    db.commit()
    assert ack == 5
    # D-481: values keep their second offset - leading None up to second 5
    assert wr.recording_values(wr.get_recording(db, event.id, "trk-rec")) == [None] * 5 + [0.9, 0.8]


def test_merge_double_send_deduplicates(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, 0.5], [1, 0.6]])
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, 0.5], [1, 0.6], [2, 0.4]])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr._load_seconds(row) == {0: 0.5, 1: 0.6, 2: 0.4}


def test_merge_ignores_malformed_samples(db, event, song):
    ack = wr.merge_samples(db, event.id, "trk-rec", 10000, [["x", 1], [None, 2], [3, "no"], [4, 0.3], {"second_index": 5, "value": 0.2}])
    db.commit()
    assert ack == 5
    assert wr._load_seconds(wr.get_recording(db, event.id, "trk-rec")) == {4: 0.3, 5: 0.2}


# --- finalization ---


def test_finalize_complete_when_seconds_cover_duration(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, 0.5] for i in range(10)])
    status = wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert status == "complete"
    assert wr.get_recording(db, event.id, "trk-rec").status == "complete"


def test_finalize_partial_below_duration(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, 0.5] for i in range(4)])
    status = wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert status == "partial"
    assert wr.needs_recording(db, event.id, "trk-rec") is True  # partial -> record again on replay
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[9, 0.5]])
    assert wr.needs_recording(db, event.id, "trk-rec") is True  # growing -> request stays alive (daemon restart)
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, 0.5] for i in range(10)])
    assert wr.finalize_recording(db, event.id, "trk-rec", 10000) == "complete"
    assert wr.needs_recording(db, event.id, "trk-rec") is False  # complete -> never re-record


def test_needs_recording_true_without_row(db, event, song):
    assert wr.needs_recording(db, event.id, "trk-rec") is True


# --- heartbeat protocol ---


def test_heartbeat_merges_samples_and_acks(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    res = device_routes.heartbeat(_beat(PLAYING, samples=[[0, 0.5], [1, 0.6]]), db=db, x_device_token="tok")
    assert res["waveform_ack"] == 1
    assert res["waveform_record_requested"]["spotify_track_id"] == "trk-rec"
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row is not None and row.status == "growing"
    # samples must not leak into the keep-last-known report
    assert "waveform_samples" not in json.loads(device.last_report_json)


def test_heartbeat_waveform_ack_dedup_on_resend(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    device_routes.heartbeat(_beat(PLAYING, samples=[[0, 0.5], [1, 0.6]]), db=db, x_device_token="tok")
    db.commit()
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 5000}, samples=[[0, 0.5], [1, 0.6], [2, 0.9]]), db=db, x_device_token="tok")
    db.commit()
    assert res["waveform_ack"] == 2
    assert wr._load_seconds(wr.get_recording(db, event.id, "trk-rec")) == {0: 0.5, 1: 0.6, 2: 0.9}


def test_heartbeat_no_samples_no_ack_and_no_request_when_complete(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, 0.5] for i in range(10)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    assert "waveform_ack" not in res
    assert "waveform_record_requested" not in res  # complete -> daemon stays silent


def test_heartbeat_record_request_only_when_data_missing(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    res = device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    assert res["waveform_record_requested"] == {"spotify_track_id": "trk-rec", "duration_ms": 10000}
    # partial row -> request again (supplement on replay)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, 0.5]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    assert res["waveform_record_requested"]["spotify_track_id"] == "trk-rec"


def test_heartbeat_ignores_waveform_fields_in_api_mode(db, event, song, device, monkeypatch):
    _api_mode(monkeypatch)
    res = device_routes.heartbeat(_beat(PLAYING, samples=[[0, 0.5]]), db=db, x_device_token="tok")
    assert "waveform_ack" not in res
    assert "waveform_record_requested" not in res
    assert wr.get_recording(db, event.id, "trk-rec") is None


def test_heartbeat_finalizes_on_stop_and_on_track_change(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    device_routes.heartbeat(_beat(PLAYING, samples=[[i, 0.5] for i in range(10)]), db=db, x_device_token="tok")
    db.commit()
    # stop -> finalize current track as complete (10 s >= 10 s duration)
    res = device_routes.heartbeat(_beat({"playing": False, "title": "Testlied", "artist": "Künstler", "position_ms": 10000}), db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").status == "complete"
    # track change -> finalizes the PREVIOUS track, the new one keeps growing
    device_routes.heartbeat(_beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100}, samples=[[0, 0.4], [1, 0.5], [2, 0.6]]), db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").status == "complete"
    assert wr.get_recording(db, event.id, "trk-other").status == "growing"
    # stop on the new track -> it is finalized as partial (3 s of 8 s)
    device_routes.heartbeat(_beat({"playing": False, "title": "Anderer", "artist": "Andere", "position_ms": 3000}), db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-other").status == "partial"


# --- API read paths ---


def test_waveforms_endpoint_serves_recordings_in_daemon_mode(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, 0.5], [1, 0.9]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = public_routes.public_waveforms(ids="trk-rec,trk-unknown", db=db)
    assert res["waveforms"]["trk-rec"] == [0.5, 0.9]
    assert "trk-unknown" not in res["waveforms"]


def test_waveforms_endpoint_ignores_recordings_in_api_mode(db, event, song, monkeypatch):
    _api_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, 0.5]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert res["waveforms"] == {}


# --- D-481: partial recordings keep their second offset in the complete read path ---


def test_d481_partial_recording_keeps_offset(db, event, song):
    # recording started at second 30 (daemon started mid-song): the values list carries
    # 30 leading None so bar i stays second i after a reload
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[30, 0.5], [32, 0.9]])
    status = wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert status == "partial"
    row = wr.get_recording(db, event.id, "trk-rec")
    values = wr.recording_values(row)
    assert len(values) == 33
    assert values[:30] == [None] * 30
    assert values[30] == 0.5 and values[31] is None and values[32] == 0.9


def test_d481_waveforms_endpoint_serves_offset(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[30, 0.5], [31, 0.9]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert res["waveforms"]["trk-rec"] == [None] * 30 + [0.5, 0.9]


def test_d481_complete_recording_stays_dense_from_second_zero(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, 0.5] for i in range(10)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert res["waveforms"]["trk-rec"] == [0.5] * 10  # complete -> unchanged, no padding


async def test_status_live_fields_in_daemon_mode(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    now = datetime.now(timezone.utc)
    device.last_report_json = json.dumps({"playback": PLAYING, "audio_devices": [], "loopback_available": True})
    device.last_seen = to_iso(now)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, 0.5], [1, 0.8], [2, 0.3]])
    db.commit()
    res = await public_routes.public_status(db=db)
    assert res["waveform_source"] == "daemon"
    assert res["waveform_capture_available"] is True
    cur = res["current"]
    assert cur["spotify_track_id"] == "trk-rec"
    assert cur["waveform_seconds_collected"] == 3
    assert cur["waveform_live"] == {"0": 0.5, "1": 0.8, "2": 0.3}
    assert cur["waveform_recording_status"] == "growing"


async def test_status_capture_unavailable_when_daemon_offline(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    device.last_seen = to_iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    db.commit()
    res = await public_routes.public_status(db=db)
    assert res["waveform_capture_available"] is False


def test_delete_event_recordings_cleanup(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, 0.5]])
    db.commit()
    assert wr.delete_event_recordings(db, event.id) == 1
    assert wr.get_recording(db, event.id, "trk-rec") is None
