"""D-472/D-484 tests: daemon-recorded waveform storage (100 ms stereo blocks), heartbeat
protocol (waveform_samples / waveform_ack / waveform_record_requested), finalization,
legacy 1 s row normalization and the live status fields.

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


# --- merge logic (D-484: 100 ms stereo [l, r] pairs) ---


def test_merge_samples_creates_growing_row(db, event, song):
    ack = wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.4]], [1, [0.7, 0.7]], [2, 0.6]])
    db.commit()
    assert ack == 2
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "growing"
    assert row.block_ms == 100
    # scalar value in a pair slot is upmixed to [v, v]
    assert wr.recording_values(row) == [[0.5, 0.4], [0.7, 0.7], [0.6, 0.6]]


def test_merge_accepts_dict_form_with_both_channels(db, event, song):
    ack = wr.merge_samples(db, event.id, "trk-rec", 10000, [{"block_index": 3, "channels": [0.2, 0.3]}, {"index": 4, "value": [0.1, 0.1]}])
    db.commit()
    assert ack == 4
    assert wr._load_blocks(wr.get_recording(db, event.id, "trk-rec")) == {3: [0.2, 0.3], 4: [0.1, 0.1]}


def test_merge_seek_back_keeps_existing_values(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[50, [0.9, 0.9]], [60, [0.8, 0.8]]])
    # seek back to block 50 with a different (wrong) value: must NOT overwrite
    ack = wr.merge_samples(db, event.id, "trk-rec", 10000, [[50, [0.1, 0.1]]])
    db.commit()
    assert ack == 50
    # D-481: values keep their block offset - leading None up to block 50
    values = wr.recording_values(wr.get_recording(db, event.id, "trk-rec"))
    assert values[:50] == [None] * 50
    assert values[50] == [0.9, 0.9] and values[60] == [0.8, 0.8]


def test_merge_double_send_deduplicates(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]], [1, [0.6, 0.6]]])
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]], [1, [0.6, 0.6]], [2, [0.4, 0.4]]])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr._load_blocks(row) == {0: [0.5, 0.5], 1: [0.6, 0.6], 2: [0.4, 0.4]}


def test_merge_ignores_malformed_samples(db, event, song):
    ack = wr.merge_samples(db, event.id, "trk-rec", 10000, [["x", 1], [None, 2], [3, "no"], [4, [0.3, 0.3]], {"block_index": 5, "channels": [0.2, 0.2]}])
    db.commit()
    assert ack == 5
    assert wr._load_blocks(wr.get_recording(db, event.id, "trk-rec")) == {4: [0.3, 0.3], 5: [0.2, 0.2]}


# --- finalization (D-484: complete iff len(blocks) * block_ms >= duration_ms) ---


def test_finalize_complete_when_blocks_cover_duration(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])  # 100 * 100 ms = 10 s
    status = wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert status == "complete"
    assert wr.get_recording(db, event.id, "trk-rec").status == "complete"


def test_finalize_partial_below_duration(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(4)])  # 400 ms of 10 s
    status = wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert status == "partial"
    assert wr.needs_recording(db, event.id, "trk-rec") is True  # partial -> record again on replay
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[90, [0.5, 0.5]]])
    assert wr.needs_recording(db, event.id, "trk-rec") is True  # growing -> request stays alive (daemon restart)
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    assert wr.finalize_recording(db, event.id, "trk-rec", 10000) == "complete"
    assert wr.needs_recording(db, event.id, "trk-rec") is False  # complete -> never re-record


def test_finalize_legacy_row_uses_1000ms_blocks(db, event, song):
    # D-484: a legacy row (block_ms = 1000, one mono float per second) finalizes on its own grid
    now = to_iso(datetime.now(timezone.utc))
    db.add(TrackWaveformRecording(event_id=event.id, spotify_track_id="trk-rec", seconds=json.dumps({str(i): 0.5 for i in range(10)}),
                                  duration_ms=10000, status="growing", block_ms=1000, created_at=now, updated_at=now))
    db.commit()
    assert wr.finalize_recording(db, event.id, "trk-rec", 10000) == "complete"  # 10 s * 1000 ms >= 10 s


def test_needs_recording_true_without_row(db, event, song):
    assert wr.needs_recording(db, event.id, "trk-rec") is True


# --- heartbeat protocol ---


def test_heartbeat_merges_samples_and_acks(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    res = device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]], [1, [0.6, 0.6]]]), db=db, x_device_token="tok")
    assert res["waveform_ack"] == 1
    assert res["waveform_record_requested"]["spotify_track_id"] == "trk-rec"
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row is not None and row.status == "growing" and row.block_ms == 100
    # samples must not leak into the keep-last-known report
    assert "waveform_samples" not in json.loads(device.last_report_json)


def test_heartbeat_waveform_ack_dedup_on_resend(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]], [1, [0.6, 0.6]]]), db=db, x_device_token="tok")
    db.commit()
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 5000}, samples=[[0, [0.5, 0.5]], [1, [0.6, 0.6]], [2, [0.9, 0.9]]]), db=db, x_device_token="tok")
    db.commit()
    assert res["waveform_ack"] == 2
    assert wr._load_blocks(wr.get_recording(db, event.id, "trk-rec")) == {0: [0.5, 0.5], 1: [0.6, 0.6], 2: [0.9, 0.9]}


def test_heartbeat_no_samples_no_ack_and_no_request_when_complete(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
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
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    assert res["waveform_record_requested"]["spotify_track_id"] == "trk-rec"


def test_heartbeat_ignores_waveform_fields_in_api_mode(db, event, song, device, monkeypatch):
    _api_mode(monkeypatch)
    res = device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]]]), db=db, x_device_token="tok")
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
    device_routes.heartbeat(_beat(PLAYING, samples=[[i, [0.5, 0.5]] for i in range(100)]), db=db, x_device_token="tok")
    db.commit()
    # stop -> finalize current track as complete (100 blocks * 100 ms = 10 s >= 10 s duration)
    res = device_routes.heartbeat(_beat({"playing": False, "title": "Testlied", "artist": "Künstler", "position_ms": 10000}), db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").status == "complete"
    # track change -> finalizes the PREVIOUS track, the new one keeps growing
    device_routes.heartbeat(_beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100}, samples=[[0, [0.4, 0.4]], [1, [0.5, 0.5]], [2, [0.6, 0.6]]]), db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").status == "complete"
    assert wr.get_recording(db, event.id, "trk-other").status == "growing"
    # stop on the new track -> it is finalized as partial (3 blocks * 100 ms = 300 ms of 8 s)
    device_routes.heartbeat(_beat({"playing": False, "title": "Anderer", "artist": "Andere", "position_ms": 3000}), db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-other").status == "partial"


# --- API read paths ---


def test_waveforms_endpoint_serves_recordings_in_daemon_mode(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]], [1, [0.9, 0.8]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = public_routes.public_waveforms(ids="trk-rec,trk-unknown", db=db)
    assert res["waveforms"]["trk-rec"] == [[0.5, 0.5], [0.9, 0.8]]  # D-484: [l, r] pairs on the 100 ms grid
    assert "trk-unknown" not in res["waveforms"]


def test_waveforms_endpoint_ignores_recordings_in_api_mode(db, event, song, monkeypatch):
    _api_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert res["waveforms"] == {}


# --- D-481: partial recordings keep their block offset in the complete read path ---


def test_d481_partial_recording_keeps_offset(db, event, song):
    # recording started at block 300 = second 30 (daemon started mid-song): the values
    # list carries 300 leading None so slot i stays 100 ms slot i after a reload
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[300, [0.5, 0.5]], [320, [0.9, 0.9]]])
    status = wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert status == "partial"
    row = wr.get_recording(db, event.id, "trk-rec")
    values = wr.recording_values(row)
    assert len(values) == 321
    assert values[:300] == [None] * 300
    assert values[300] == [0.5, 0.5] and values[301] is None and values[320] == [0.9, 0.9]


def test_d481_waveforms_endpoint_serves_offset(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[300, [0.5, 0.5]], [310, [0.9, 0.9]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert res["waveforms"]["trk-rec"] == [None] * 300 + [[0.5, 0.5]] + [None] * 9 + [[0.9, 0.9]]


def test_d481_complete_recording_stays_dense_from_block_zero(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(10)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert res["waveforms"]["trk-rec"] == [[0.5, 0.5]] * 10  # complete -> unchanged, no padding


# --- D-484: legacy rows (block_ms = 1000, mono float per second) are upsampled on read ---


def _legacy_row(db, event, track_id="trk-rec", seconds=None, status="complete", duration_ms=10000):
    now = to_iso(datetime.now(timezone.utc))
    row = TrackWaveformRecording(
        event_id=event.id, spotify_track_id=track_id, seconds=json.dumps(seconds or {"0": 0.5, "2": 0.9}),
        duration_ms=duration_ms, status=status, block_ms=1000, created_at=now, updated_at=now,
    )
    db.add(row)
    db.commit()
    return row


def test_legacy_row_is_upsampled_to_100ms_stereo_on_read(db, event, song):
    row = _legacy_row(db, event, seconds={"0": 0.5, "2": 0.9})
    values = wr.recording_values(row)
    assert len(values) == 30  # second 2 -> 10x upsampled to slots 0..29
    assert values[:10] == [[0.5, 0.5]] * 10  # second 0 -> slots 0..9, mono upmix
    assert values[10:20] == [None] * 10  # second 1 missing -> gap
    assert values[20:] == [[0.9, 0.9]] * 10  # second 2 -> slots 20..29


def test_legacy_row_served_upsampled_via_waveforms_endpoint(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    _legacy_row(db, event)
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert res["waveforms"]["trk-rec"] == [[0.5, 0.5]] * 10 + [None] * 10 + [[0.9, 0.9]] * 10


def test_legacy_row_live_waveform_upsampled(db, event, song):
    _legacy_row(db, event, seconds={"0": 0.5, "1": 0.8}, status="growing")
    live = wr.live_waveform(db, event.id, "trk-rec")
    assert live["blocks_collected"] == 20
    assert live["values"]["0"] == [0.5, 0.5] and live["values"]["19"] == [0.8, 0.8]


def test_merge_into_legacy_row_expands_to_new_grid_without_data_loss(db, event, song):
    _legacy_row(db, event, seconds={"0": 0.5, "2": 0.9}, status="partial")
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[35, [0.7, 0.7]]])  # beyond the legacy range
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.block_ms == 100  # moved onto the 100 ms grid
    values = wr.recording_values(row)
    assert len(values) == 36
    assert values[:10] == [[0.5, 0.5]] * 10 and values[20:30] == [[0.9, 0.9]] * 10 and values[35] == [0.7, 0.7]


async def test_status_live_fields_in_daemon_mode(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    now = datetime.now(timezone.utc)
    device.last_report_json = json.dumps({"playback": PLAYING, "audio_devices": [], "loopback_available": True})
    device.last_seen = to_iso(now)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]], [1, [0.8, 0.8]], [2, [0.3, 0.3]]])
    db.commit()
    res = await public_routes.public_status(db=db)
    assert res["waveform_source"] == "daemon"
    assert res["waveform_capture_available"] is True
    cur = res["current"]
    assert cur["spotify_track_id"] == "trk-rec"
    assert cur["waveform_blocks_collected"] == 3
    assert cur["waveform_live"] == {"0": [0.5, 0.5], "1": [0.8, 0.8], "2": [0.3, 0.3]}
    assert cur["waveform_recording_status"] == "growing"


async def test_status_capture_unavailable_when_daemon_offline(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    device.last_seen = to_iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    db.commit()
    res = await public_routes.public_status(db=db)
    assert res["waveform_capture_available"] is False


def test_delete_event_recordings_cleanup(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]]])
    db.commit()
    assert wr.delete_event_recordings(db, event.id) == 1
    assert wr.get_recording(db, event.id, "trk-rec") is None
