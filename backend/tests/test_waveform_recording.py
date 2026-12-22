"""D-472/D-484 tests: daemon-recorded waveform storage (100 ms stereo blocks), heartbeat
protocol (waveform_samples / waveform_ack / waveform_record_requested), finalization,
legacy 1 s row normalization and the live status fields.

No real Spotify call anywhere (S-03); the daemon is simulated by calling the
heartbeat route directly with a waveform_samples payload.
"""

from __future__ import annotations

import os

# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")
import asyncio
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
    """Switch the routes under test to waveform_source mode 'daemon'. The ack mode is
    pinned to 'dominant' (legacy D-567 immediate ack) so the pre-D-612 assertions on the
    first beat keep testing the merge behavior; the D-612 tests below set the mode
    explicitly (lazy default / replay / invalid)."""
    fake = lambda: SimpleNamespace(waveform_source="daemon", waveform_ack_mode="dominant")
    monkeypatch.setattr("app.routes.device.get_settings", fake)
    monkeypatch.setattr("app.routes.public.get_settings", fake)


def _daemon_mode_ack(monkeypatch, mode):
    """Daemon mode with an explicit WAVEFORM_ACK_MODE (D-612)."""
    fake = lambda: SimpleNamespace(waveform_source="daemon", waveform_ack_mode=mode)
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
    req = res["waveform_record_requested"]
    assert req["spotify_track_id"] == "trk-rec" and req["duration_ms"] == 10000
    assert req["mode"] == "initial"  # D-497: initial mode captures the whole track
    assert "missing_blocks" not in req  # D-493 window only in partial_refetch mode
    # partial row with 2 finished plays -> partial_refetch, request again (supplement on replay)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    wr.get_recording(db, event.id, "trk-rec").recording_plays = 2
    db.commit()
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 5000}), db=db, x_device_token="tok")
    req = res["waveform_record_requested"]
    assert req["spotify_track_id"] == "trk-rec"
    assert req["mode"] == "partial_refetch"  # D-497
    # D-594: ALL missing raster indices (row has only block 0 of 100) - no window/cap
    assert req["missing_blocks"] == list(range(1, 100))


def test_d591_heartbeat_record_request_is_v2_object_with_legacy_mode(db, event, song, device, monkeypatch):
    # D-591: waveform_record_requested is the protocol-v2 object (action/scope/warmup/
    # analysis); the legacy "mode" string rides in parallel for old daemons
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    res = device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    req = res["waveform_record_requested"]
    assert req["action"] == "start"
    assert req["spotify_track_id"] == "trk-rec" and req["duration_ms"] == 10000
    assert req["scope"] == "full"  # initial mode -> full capture
    assert req["warmup"] == "warm"
    assert req["analysis"] == {"features": True, "bpm": True, "key": True}
    assert req["mode"] == "initial"  # legacy parallel field (downward compatible, K2)
    assert "missing_blocks" not in req  # only scope partial carries the list
    # partial_refetch -> scope partial + missing_blocks (legacy mode kept)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    wr.get_recording(db, event.id, "trk-rec").recording_plays = 2
    db.commit()
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 5000}), db=db, x_device_token="tok")
    req = res["waveform_record_requested"]
    assert req["scope"] == "partial" and req["mode"] == "partial_refetch"
    assert isinstance(req["missing_blocks"], list) and len(req["missing_blocks"]) > 0


def test_d592_samples_without_active_session_are_acked_but_discarded(db, event, song, device, monkeypatch):
    # D-592: the daemon sends samples on every beat while playing (D-591) - without an
    # active recording session (here: the row is already complete, mode None) the batch
    # is discarded server-side but still acked; the complete row never flips to growing
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = device_routes.heartbeat(_beat(PLAYING, samples=[[50, [0.9, 0.9]], [101, [0.9, 0.9]]]), db=db, x_device_token="tok")
    db.commit()
    assert res["waveform_ack"] == 101  # acked (the daemon may delete the batch)...
    assert "waveform_record_requested" not in res  # complete -> no request
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "complete"  # ...but not merged: status unchanged, no new blocks
    assert wr._load_blocks(row) == {i: [0.5, 0.5] for i in range(100)}
    device_routes._wf_sessions.clear()


def test_d592_silence_play_sends_stop_request(db, event, song, device, monkeypatch):
    # D-592: when the active session's levels already classify the play as silence (A3),
    # the next heartbeat request carries action "stop" (the play-end evaluation in
    # _end_wf_play still discards the delivered samples)
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    res = device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    assert res["waveform_record_requested"]["action"] == "start"
    # deliver a mostly-silent play (>= 90% of blocks below SILENCE_FLOOR)
    silent = [[i, [0.001, 0.001]] for i in range(20)]
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 2500}, samples=silent), db=db, x_device_token="tok")
    db.commit()
    assert res["waveform_record_requested"]["action"] == "stop"  # A3 silence detected mid-play
    device_routes._wf_sessions.clear()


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
    # D-497: varying levels (0.3..0.8) so the play is not classified as silence/noise (A3)
    varying = [[i, [0.3 + 0.5 * ((i % 10) / 9), 0.3 + 0.5 * ((i % 10) / 9)]] for i in range(100)]
    device_routes.heartbeat(_beat(PLAYING, samples=varying), db=db, x_device_token="tok")
    db.commit()
    # stop -> finalize current track as complete (100 blocks * 100 ms = 10 s >= 10 s duration)
    res = device_routes.heartbeat(_beat({"playing": False, "title": "Testlied", "artist": "Künstler", "position_ms": 10000}), db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").status == "complete"
    assert wr.get_recording(db, event.id, "trk-rec").recording_plays == 1  # D-497: one counted play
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
    device_routes._wf_sessions.clear()  # module-global sessions must not leak between tests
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
    # D-503: without a recording session (no heartbeat opened one here) the frontier
    # is 0 - the floor is inactive and pins nothing; waveform_live still carries the row
    assert cur["waveform_blocks_collected"] == 0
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


# --- D-487: admin waveform invalidation ---


def _actor(db):
    from sqlalchemy import select

    from app.models import User

    u = db.execute(select(User).where(User.role == "admin")).scalars().first()
    if u is None:
        from app.auth.passwords import hash_password

        u = User(username="adm", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(datetime.now(timezone.utc)))
        db.add(u)
        db.commit()
    return u


def _invalidate(db, event, song):
    import asyncio

    from app.routes import admin_playlist as ap

    return asyncio.run(ap.invalidate_song_waveform(song.id, db=db, actor=_actor(db)))


def test_d487_invalidate_marks_row_and_writes_audit(db, event, song):
    from app.models import AuditLog
    from sqlalchemy import select as _select

    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]], [1, [0.9, 0.9]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert _invalidate(db, event, song) == {"ok": True}
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "invalidated"
    entries = db.execute(_select(AuditLog).where(AuditLog.action == "waveform_invalidate")).scalars().all()
    assert len(entries) == 1
    payload = json.loads(entries[0].payload_json)
    assert payload["spotify_track_id"] == "trk-rec" and payload["song_id"] == song.id
    # idempotent: already invalidated -> still ok, no status flip
    assert _invalidate(db, event, song) == {"ok": True}
    assert wr.get_recording(db, event.id, "trk-rec").status == "invalidated"


def test_d487_invalidate_without_row_is_ok_and_404_for_unknown_song(db, event, song):
    import asyncio

    from fastapi import HTTPException

    from app.routes import admin_playlist as ap

    assert _invalidate(db, event, song) == {"ok": True}  # no row -> idempotent ok
    with pytest.raises(HTTPException) as exc:
        asyncio.run(ap.invalidate_song_waveform(999, db=db, actor=_actor(db)))
    assert exc.value.status_code == 404


def test_d487_invalidated_row_still_served_and_triggers_rerecord(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert _invalidate(db, event, song) == {"ok": True}
    db.commit()
    # needs_recording True for invalidated -> the daemon gets a record request again
    assert wr.needs_recording(db, event.id, "trk-rec") is True
    # the old wave stays visible via the complete read path
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert res["waveforms"]["trk-rec"] == [[0.5, 0.5]] * 100
    # first new sample delivery resets the stored values -> recording starts at block 0
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.9, 0.8]]])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "growing"
    assert wr._load_blocks(row) == {0: [0.9, 0.8]}


def test_d487_playlist_view_carries_waveform_source(db, event, song):
    import asyncio

    from app.routes import admin_playlist as ap

    res = asyncio.run(ap.get_playlist(db=db, actor=_actor(db)))
    assert res["waveform_source"] in ("off", "api", "daemon")


@pytest.fixture()
def api_client(monkeypatch):
    """File-backed DB + TestClient (in-memory SQLite does not survive the client's
    worker threads); mirrors the endpoint-level pattern of test_playlist_shuffle."""
    import os
    from pathlib import Path as _Path

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.auth.passwords import hash_password
    from app.config import get_settings
    from app.db import Base, get_db
    from app.main import create_app
    from app.models import Event, EventConfig, Song, User
    from tests.conftest import seed_roles

    monkeypatch.setenv("DATABASE_URL", f"sqlite:////tmp/lan-playlist-test-{_XDIST}-wf-api.db")
    monkeypatch.setenv("ADMIN_USERNAME", "adm-env")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-password-123")
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    get_settings.cache_clear()
    # the module-global engine may already be cached from an earlier test pointing at
    # the default ./data/app.db - reset it so the app uses the tmp file
    import app.db as app_db

    app_db._engine = None
    app_db._SessionLocal = None
    for suffix in ("", "-wal", "-shm"):
        _Path(f"/tmp/lan-playlist-test-{_XDIST}-wf-api.db{suffix}").unlink(missing_ok=True)
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-wf-api.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    seed_roles(db)
    now_dt = datetime.now(timezone.utc)
    now = to_iso(now_dt)
    db.add_all([
        User(username="adm", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=now),
        User(username="plain", role="user", password_hash=hash_password("user-password-123"), login_disabled=0, created_at=now),
    ])
    event = Event(name="Party", start_ts=to_iso(now_dt - timedelta(hours=1)), end_ts=to_iso(now_dt + timedelta(days=2)),
                  latest_add_time=None, active_playlist_id="playlist123", status="active",
                  location_lat=52.5, location_lng=13.4, timezone="Europe/Berlin", created_at=now)
    db.add(event)
    db.commit()
    db.add(EventConfig(event_id=event.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8,
                       bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0,
                       budget_reset_mode="additive", sunrise_source="sunrise"))
    song = Song(event_id=event.id, spotify_track_id="trk-rec", title="Testlied", artist="Künstler",
                duration_ms=10000, added_by_user_id=None, added_at=now, position_in_playlist=1)
    db.add(song)
    db.commit()
    app = create_app()

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c, db, event, song
    app.dependency_overrides.clear()
    db.close()


def test_d487_invalidate_endpoint_requires_playlist_edit(api_client):
    c, db, event, song = api_client
    r = c.post("/api/auth/login", json={"username": "plain", "password": "user-password-123"})
    assert r.status_code == 200
    r = c.post(f"/api/admin/playlist/songs/{song.id}/waveform/invalidate")
    assert r.status_code == 403
    r = c.post("/api/auth/login", json={"username": "adm", "password": "admin-password-123"})
    assert r.status_code == 200
    r = c.post(f"/api/admin/playlist/songs/{song.id}/waveform/invalidate")
    assert r.status_code == 200 and r.json() == {"ok": True}
    r = c.get("/api/admin/playlist")
    assert r.status_code == 200 and "waveform_source" in r.json()


# --- D-492: waveform_recording_needed in /api/public/status ---


async def test_d492_recording_needed_field(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    device.last_report_json = json.dumps({"playback": PLAYING, "audio_devices": [], "loopback_available": True})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    # no recording row -> needed
    res = await public_routes.public_status(db=db)
    assert res["waveform_recording_needed"] is True
    # complete recording -> not needed
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = await public_routes.public_status(db=db)
    assert res["waveform_recording_needed"] is False
    # invalidated -> needed again (D-487)
    from app.routes import admin_playlist as _ap

    await _ap.invalidate_song_waveform(song.id, db=db, actor=_actor(db))
    db.commit()
    res = await public_routes.public_status(db=db)
    assert res["waveform_recording_needed"] is True
    # no current song -> false
    device.last_report_json = json.dumps({"playback": {"playing": False, "title": "", "artist": "", "position_ms": 0}, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    res = await public_routes.public_status(db=db)
    assert res["current"] is None
    assert res["waveform_recording_needed"] is False
    # api mode -> null
    _api_mode(monkeypatch)
    device.last_report_json = json.dumps({"playback": PLAYING, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    res = await public_routes.public_status(db=db)
    assert res["waveform_recording_needed"] is None


# --- D-594: missing_blocks returns ALL missing raster indices (no window, no cap; aendert D-493/D-546) ---


def test_d594_missing_blocks_all_raster(db, event, song):
    # blocks 0..9 and 20..29 present of 2000 (200 s song) -> every other raster index missing
    wr.merge_samples(db, event.id, "trk-rec", 200000, [[i, [0.5, 0.5]] for i in range(10)] + [[i, [0.5, 0.5]] for i in range(20, 30)])
    db.commit()
    missing = wr.missing_blocks(db, event.id, "trk-rec", 5)  # legacy args accepted, ignored
    assert missing == [i for i in range(2000) if not (i < 10 or 20 <= i < 30)]
    assert missing == sorted(missing) and len(missing) == 1980
    assert 0 not in missing and 9 not in missing and 20 not in missing and 29 not in missing
    assert 10 in missing and 1999 in missing
    # no row at all -> no raster expectation -> empty list (was: the window range before)
    assert wr.missing_blocks(db, event.id, "trk-unknown", 0) == []


def test_d594_heartbeat_record_request_carries_all_missing_blocks(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    wr.merge_samples(db, event.id, "trk-rec", 200000, [[0, [0.5, 0.5]], [1, [0.6, 0.6]]])
    wr.get_recording(db, event.id, "trk-rec").recording_plays = 2  # D-497: partial_refetch mode
    db.commit()
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 50000}), db=db, x_device_token="tok")  # current block 500
    req = res["waveform_record_requested"]
    assert req["spotify_track_id"] == "trk-rec"
    assert req["mode"] == "partial_refetch" and req["scope"] == "partial"  # D-497/D-591
    # D-594: ALL missing raster indices (row duration 200000 -> raster 0..1999, row has 0..1)
    assert req["missing_blocks"] == list(range(2, 2000))
    db.commit()
    # after the heartbeat the row duration follows the song (10000 ms -> raster 0..99) and
    # merging block 42 removes it from the list
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 50000}, samples=[[42, [0.7, 0.7]]]), db=db, x_device_token="tok")
    assert 42 not in res["waveform_record_requested"]["missing_blocks"]
    assert res["waveform_record_requested"]["missing_blocks"] == [i for i in range(2, 100) if i != 42]
    device_routes._wf_sessions.clear()


# --- D-495: invalidate ALL waveforms of the active event ---


def test_d495_invalidate_all_marks_every_row_and_audits(db, event, song):
    import asyncio

    from app.models import AuditLog
    from app.routes import admin_playlist as ap
    from sqlalchemy import select as _select

    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2)
    db.add(other)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]]])
    wr.merge_samples(db, event.id, "trk-other", 8000, [[0, [0.4, 0.4]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = asyncio.run(ap.invalidate_all_waveforms(db=db, actor=_actor(db)))
    assert res == {"ok": True, "invalidated": 2}
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").status == "invalidated"
    assert wr.get_recording(db, event.id, "trk-other").status == "invalidated"
    entries = db.execute(_select(AuditLog).where(AuditLog.action == "waveform_invalidate")).scalars().all()
    assert any(json.loads(e.payload_json).get("scope") == "all" and json.loads(e.payload_json).get("invalidated") == 2 for e in entries)
    # idempotent: second call flips nothing
    assert asyncio.run(ap.invalidate_all_waveforms(db=db, actor=_actor(db))) == {"ok": True, "invalidated": 0}


def test_d495_invalidate_all_endpoint_permission(api_client):
    c, db, event, song = api_client
    r = c.post("/api/auth/login", json={"username": "plain", "password": "user-password-123"})
    assert r.status_code == 200
    assert c.post("/api/admin/playlist/waveforms/invalidate").status_code == 403
    r = c.post("/api/auth/login", json={"username": "adm", "password": "admin-password-123"})
    assert r.status_code == 200
    r = c.post("/api/admin/playlist/waveforms/invalidate")
    assert r.status_code == 200 and r.json() == {"ok": True, "invalidated": 0}  # no rows yet


# --- D-497: multi-pass recording rules (mode tree, silence/noise discard, revalidation, freeze) ---

VARYING = lambda n, base=0.3: [[i, [base + 0.5 * ((i % 10) / 9), base + 0.5 * ((i % 10) / 9)]] for i in range(n)]


def test_d497_recording_mode_tree(db, event, song):
    # D-534: the tree decides from the actual block bestand (coverage), not the status field
    assert wr.recording_mode(None) == "initial"
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[0, [0.5, 0.5]]])  # 1 of 100 expected blocks
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.recording_mode(row) == "initial"  # growing, 0 plays, missing blocks
    row.recording_plays = 1
    assert wr.recording_mode(row) == "full_revalidation"
    row.recording_plays = 2
    assert wr.recording_mode(row) == "partial_refetch"
    row.recording_plays = 3
    assert wr.recording_mode(row) == "full_revalidation"  # coverage 0.01 < 0.98 -> never frozen below 98%
    assert wr.needs_recording(db, event.id, "trk-rec") is True
    # plays >= 3 with coverage >= 0.98 -> gap refetch over the partial_refetch transport
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(1, 99)])
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.coverage_of(row) == 0.99
    assert wr.recording_mode(row) == "partial_refetch"  # gap refetch, plays >= 3
    # coverage == 1.0 -> None (D-472 stays)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[99, [0.5, 0.5]]])
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.is_complete(row) and wr.recording_mode(row) is None
    assert not wr.needs_recording(db, event.id, "trk-rec")
    # a "complete" STATUS with a damaged block bestand falls back automatically (D-534)
    wr.get_recording(db, event.id, "trk-rec").status = "complete"
    db.commit()
    assert wr.recording_mode(wr.get_recording(db, event.id, "trk-rec")) is None
    wr.discard_blocks(db, event.id, "trk-rec", [5])
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "complete" and wr.recording_mode(row) == "partial_refetch"  # 0.99 coverage, plays 3
    assert wr.needs_recording(db, event.id, "trk-rec") is True
    row.revalidation_pending = 1
    assert wr.recording_mode(row) == "full_revalidation"  # pending keeps the stage
    row.status = "invalidated"
    assert wr.recording_mode(row) == "initial"
    db.commit()


def test_d497_is_silent_or_noise_thresholds(db, event, song):
    assert wr.is_silent_or_noise([])  # no audio at all
    assert wr.is_silent_or_noise([0.01] * 100)  # >= 90% below SILENCE_FLOOR -> silent
    assert wr.is_silent_or_noise([0.5] * 100)  # flat + mean >= 0.03 -> noise
    assert not wr.is_silent_or_noise([0.3 + 0.5 * ((i % 10) / 9) for i in range(100)])  # real dynamics
    # quiet sung passage: low mean but real dynamic range -> kept
    assert not wr.is_silent_or_noise([0.04 + 0.05 * ((i % 4) / 3) for i in range(100)])
    # quiet and flat but below the noise floor mean -> not classified as noise
    assert not wr.is_silent_or_noise([0.021 + 0.004 * (i % 3) for i in range(100)])


def test_d497_apply_revalidation_corrects_small_deviation(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    db.commit()
    # D-535: deviation 0.1 <= 0.25 -> merged via the history (2nd measurement -> mean of
    # old+new), not pending, full coverage -> confirmed
    pending = wr.apply_revalidation(db, event.id, "trk-rec", [[i, [0.6, 0.55]] for i in range(100)])
    db.commit()
    assert pending is False
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.revalidation_pending == 0
    assert wr.recording_values(row)[0] == [0.55, 0.525]  # mean of [0.5, 0.5] and [0.6, 0.55]
    # coverage is 1.0 -> the history is dropped again (D-535)
    assert wr._load_history(row) == {"blocks": {}, "bpm": [], "flags": {}}


def test_d548_apply_revalidation_merges_large_deviation_and_flags_only_missing_raster(db, event, song):
    """D-548 (aendert D-497/D-535): a block deviating by 0.5 no longer sets pending -
    the value merges via the history (mean of stored+new here, coverage 1.0 then clears
    the history); pending arises only from raster indices still missing after the play."""
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    db.commit()
    # one block deviates by 0.5 (was > 0.25 threshold before D-548) -> merged, NOT pending
    samples = [[50, [1.0, 0.0]]] + [[i, [0.5, 0.5]] for i in range(100) if i != 50]
    pending = wr.apply_revalidation(db, event.id, "trk-rec", samples)
    db.commit()
    assert pending is False
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.revalidation_pending == 0
    assert wr.recording_values(row)[50] == [0.75, 0.25]  # mean of [0.5,0.5] and [1.0,0.0]
    assert wr._load_history(row) == {"blocks": {}, "bpm": [], "flags": {}}  # cleared at coverage 1.0
    # missing blocks after the play -> pending even without any deviation
    wr.merge_samples(db, event.id, "trk-rec2", 10000, [[i, [0.5, 0.5]] for i in range(50)])
    db.commit()
    pending = wr.apply_revalidation(db, event.id, "trk-rec2", [[i, [0.5, 0.5]] for i in range(50)])
    assert pending is True  # only 50 of 100 blocks -> still missing


def _play_beat(title="Testlied", artist="Künstler", pos=0, samples=None, playing=True):
    return _beat({"playing": playing, "title": title, "artist": artist, "position_ms": pos}, samples=samples)


def test_d497_full_multi_pass_flow_via_heartbeat(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    # play 1 (initial): 50 varying blocks of 100 needed -> partial, plays = 1
    device_routes.heartbeat(_play_beat(pos=0, samples=VARYING(50)), db=db, x_device_token="tok")
    device_routes.heartbeat(_play_beat(pos=10000, playing=False), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "partial" and row.recording_plays == 1
    # play 2 (full_revalidation): request mode full_revalidation, no missing_blocks
    # (first beat of the play carries no samples yet - the request goes out before the
    # daemon starts capturing; D-534 evaluates needs_recording from the block bestand)
    res = device_routes.heartbeat(_play_beat(pos=0), db=db, x_device_token="tok")
    assert res["waveform_record_requested"]["mode"] == "full_revalidation"
    assert "missing_blocks" not in res["waveform_record_requested"]
    device_routes.heartbeat(_play_beat(pos=0, samples=VARYING(100, base=0.35)), db=db, x_device_token="tok")
    device_routes.heartbeat(_play_beat(pos=10000, playing=False), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.recording_plays == 2 and row.revalidation_pending == 0  # small deviations confirmed
    # play 3 (partial_refetch): request carries mode + missing_blocks (all missing raster indices)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [])  # no-op merge keeps row
    row = wr.get_recording(db, event.id, "trk-rec")
    row.status = "partial"  # pretend a gap opened (e.g. blocks lost)
    import json as _json
    blocks = _json.loads(row.seconds)
    for k in list(blocks)[:10]:
        del blocks[k]
    row.seconds = _json.dumps(blocks)
    db.commit()
    res = device_routes.heartbeat(_play_beat(pos=0), db=db, x_device_token="tok")
    req = res["waveform_record_requested"]
    assert req["mode"] == "partial_refetch"
    # D-594: raster 0..99 minus the present blocks 10..99 -> exactly the deleted 0..9
    assert req["missing_blocks"] == list(range(0, 10))
    # the play actually delivers samples (same play, next beat) before it ends
    device_routes.heartbeat(_play_beat(pos=5000, samples=VARYING(100, base=0.3)), db=db, x_device_token="tok")
    device_routes.heartbeat(_play_beat(pos=10000, playing=False), db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").recording_plays == 3
    # play 4: frozen - no record request at all
    res = device_routes.heartbeat(_play_beat(pos=0), db=db, x_device_token="tok")
    assert "waveform_record_requested" not in res
    assert not wr.needs_recording(db, event.id, "trk-rec")
    device_routes._wf_sessions.clear()


def test_d497_silent_play_is_discarded_and_not_counted(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    # a play of pure silence (all levels below SILENCE_FLOOR) -> all samples discarded
    device_routes.heartbeat(_play_beat(pos=0, samples=[[i, [0.005, 0.005]] for i in range(50)]), db=db, x_device_token="tok")
    device_routes.heartbeat(_play_beat(pos=5000, playing=False), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row is None or wr.recording_values(row) == []  # nothing stored
    if row is not None:
        assert row.recording_plays == 0  # the play does not count
    # next play starts again at the same stage (initial)
    res = device_routes.heartbeat(_play_beat(pos=0, samples=VARYING(20)), db=db, x_device_token="tok")
    assert res["waveform_record_requested"]["mode"] == "initial"
    device_routes._wf_sessions.clear()


def test_d497_noise_play_is_discarded_but_quiet_song_kept(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    # flat loud noise -> discarded
    device_routes.heartbeat(_play_beat(pos=0, samples=[[i, [0.5, 0.5]] for i in range(50)]), db=db, x_device_token="tok")
    device_routes.heartbeat(_play_beat(pos=5000, playing=False), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row is None or wr.recording_values(row) == []
    if row is not None:
        assert row.recording_plays == 0
    # quiet but structured passage (low mean, real dynamic range) -> kept and counted
    quiet = [[i, [0.04 + 0.05 * ((i % 4) / 3)] * 2] for i in range(50)]
    device_routes.heartbeat(_play_beat(pos=0, samples=quiet), db=db, x_device_token="tok")
    device_routes.heartbeat(_play_beat(pos=5000, playing=False), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.recording_values(row) and len(wr.recording_values(row)) >= 50
    assert row.recording_plays == 1
    device_routes._wf_sessions.clear()


# --- D-519 (aendert D-499/D-505/D-511): daemon-reported key/BPM stored on the row ---


def test_d519_set_analysis_stores_key_mode_bpm_and_serves_them(db, event, song, device, monkeypatch):
    _daemon_mode(monkeypatch)
    # the daemon reports evaluated values only - stored on the recording row (upsert)
    wr.set_analysis(db, event.id, "trk-rec", key=9, mode=0, bpm=120.4)
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 9 and row.track_mode == 0 and abs(row.bpm - 120.4) < 1e-6
    assert wr.recording_key(db, event.id, "trk-rec") == {"key": 9, "mode": 0}
    # latest reported value wins; invalid values are ignored
    wr.set_analysis(db, event.id, "trk-rec", key=0, mode=1, bpm=90.0)
    wr.set_analysis(db, event.id, "trk-rec", key=99, mode=7, bpm="x")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 0 and row.track_mode == 1 and abs(row.bpm - 90.0) < 1e-6
    # live read carries the daemon-reported bpm; finalize does NOT estimate anymore
    live = wr.live_waveform(db, event.id, "trk-rec")
    assert live["bpm"] == 90.0
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    status = wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert status == "complete"
    assert wr.get_recording(db, event.id, "trk-rec").bpm == 90.0  # unchanged by finalize
    # status endpoint exposes waveform_bpm + waveform_key of the current song (daemon mode)
    import asyncio as _asyncio

    device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    db.commit()
    res = _asyncio.run(public_routes.public_status(db=db))
    assert res["current"]["spotify_track_id"] == "trk-rec"
    assert res["current"]["waveform_bpm"] == 90.0
    assert res["current"]["waveform_key"] == {"key": 0, "mode": 1}
    device_routes._wf_sessions.clear()


def test_d519_waveforms_endpoint_serves_bpms_and_keys_in_daemon_mode(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    wr.set_analysis(db, event.id, "trk-rec", key=0, mode=1, bpm=120.0)
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    res = public_routes.public_waveforms(ids="trk-rec,trk-unknown", db=db)
    assert res["bpms"]["trk-rec"] == 120.0  # daemon-reported value
    assert res["keys"]["trk-rec"] == {"key": 0, "mode": 1}  # D-519: keys map in daemon mode
    assert "trk-unknown" not in res["bpms"]
    _api_mode(monkeypatch)
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert res["bpms"] == {}  # api mode: no bpms
    assert res["keys"].get("trk-rec") is None  # api mode: keys come from TrackCache, not recordings


def test_d519_heartbeat_ingests_analysis_and_publishes_blocks_delta(db, event, song, device, monkeypatch):
    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    beat = _beat(PLAYING, samples=[[0, [0.5, 0.5]]])
    beat["track_key"] = 9  # A
    beat["track_mode"] = 0  # minor
    beat["bpm"] = 123.4
    res = device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    # stored on the recording row, popped from the keep-last-known report
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 9 and row.track_mode == 0 and abs(row.bpm - 123.4) < 1e-6
    assert "track_key" not in json.loads(device.last_report_json) and "bpm" not in json.loads(device.last_report_json)
    # the SSE blocks delta carries the evaluated values for the live frontend update
    blocks = next(d for e, d in events if e == "blocks")
    assert blocks["track_key"] == 9 and blocks["track_mode"] == 0 and abs(blocks["bpm"] - 123.4) < 1e-6
    device_routes._wf_sessions.clear()


# --- D-500: daemon version in the heartbeat, stored on the device, served by admin devices ---


def test_d500_heartbeat_stores_daemon_version_and_devices_endpoint_serves_it(db, event, song, device, monkeypatch):
    from app.routes import admin_playback as ap

    _daemon_mode(monkeypatch)
    beat = _beat(PLAYING)
    beat["daemon_version"] = "9.9.9-test"
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec") is None  # no waveform fields needed for this test
    dev = db.execute(__import__("sqlalchemy").select(__import__("app.models", fromlist=["PlaybackDevice"]).PlaybackDevice)).scalars().first()
    assert dev.daemon_version == "9.9.9-test"
    res = ap.list_devices(db=db, admin=_actor(db))
    assert res["devices"][0]["daemon_version"] == "9.9.9-test"
    # a later beat without the field keeps the last known version (persistent display value)
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 2000}), db=db, x_device_token="tok")
    db.commit()
    assert dev.daemon_version == "9.9.9-test"


# --- D-503 (aendert D-498): waveform_blocks_collected = frontier of the CURRENT play ---


def test_d503_blocks_collected_is_play_frontier_not_row_length(db, event, song, device, monkeypatch):
    import asyncio as _asyncio

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    # a COMPLETE recording already exists (100 blocks = full 10 s song)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    # a new play starts (heartbeat with song change) -> session opens with frontier 0
    device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    db.commit()
    res = _asyncio.run(public_routes.public_status(db=db))
    assert res["current"]["spotify_track_id"] == "trk-rec"
    # D-503: not the row length 100 (which would pin the position at the song end)
    assert res["current"]["waveform_blocks_collected"] == 0
    # blocks delivered in THIS play advance the frontier (highest index + 1)
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 3100}, samples=[[30, [0.6, 0.6]], [31, [0.6, 0.6]]]), db=db, x_device_token="tok")
    db.commit()
    res = _asyncio.run(public_routes.public_status(db=db))
    assert res["current"]["waveform_blocks_collected"] == 32
    # play ends, song plays again -> new session, the frontier restarts small
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 10000, "playing": False}), db=db, x_device_token="tok")
    db.commit()
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 200}, samples=[[2, [0.7, 0.7]]]), db=db, x_device_token="tok")
    db.commit()
    res = _asyncio.run(public_routes.public_status(db=db))
    assert res["current"]["waveform_blocks_collected"] == 3  # new play frontier, not 100
    device_routes._wf_sessions.clear()


# --- D-506: SSE status stream (snapshot, position/blocks delta, ping, play frontier) ---


async def test_d506_sse_stream_snapshot_delta_and_ping(db, event, song, device, monkeypatch):
    import asyncio as _asyncio

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device.last_report_json = json.dumps({"playback": PLAYING, "audio_devices": [], "loopback_available": True})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.8, 0.8]] for i in range(60)])
    wr.set_analysis(db, event.id, "trk-rec", key=9, mode=0, bpm=120.0)  # D-519: daemon-reported
    db.commit()
    monkeypatch.setattr(live_hub, "SSE_PING_SEC", 0.2)  # fast ping for the test
    resp = await public_routes.public_status_stream(db=db)
    assert resp.media_type == "text/event-stream"
    it = resp.body_iterator.__aiter__()
    try:
        first = await _asyncio.wait_for(it.__anext__(), timeout=2)
        assert "event: snapshot" in first
        snap = json.loads(first.split("data: ", 1)[1].strip())
        assert snap["position_ms"] == 3000 and snap["is_playing"] is True
        assert snap["waveform_live"]["0"] == [0.8, 0.8] and len(snap["waveform_live"]) == 60
        assert snap["blocks_collected"] == 0  # no recording session -> frontier 0 (D-503)
        assert snap["waveform_bpm"] == 120.0  # D-519: daemon-reported, not estimated
        assert snap["waveform_key"] == {"key": 9, "mode": 0}
        # a published position event reaches the open connection
        live_hub.publish("position", {"position_ms": 4200, "is_playing": True, "observed_at": "t"})
        second = await _asyncio.wait_for(it.__anext__(), timeout=2)
        assert "event: position" in second and "4200" in second
        # afterwards a ping comment line (SSE_PING_SEC patched to 0.2 s)
        third = await _asyncio.wait_for(it.__anext__(), timeout=2)
        assert third.strip() == ": ping"
    finally:
        await resp.body_iterator.aclose()
    assert not live_hub._subscribers  # unsubscribed on generator exit


def test_d506_heartbeat_publishes_position_and_blocks_with_frontier(db, event, song, device, monkeypatch):
    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    samples = [[0, [0.5, 0.5]], [1, [0.6, 0.6]]]
    device_routes.heartbeat(_beat(PLAYING, samples=samples), db=db, x_device_token="tok")
    db.commit()
    kinds = [e for e, _ in events]
    assert "position" in kinds
    pos = next(d for e, d in events if e == "position")
    assert pos["position_ms"] == 3000 and pos["is_playing"] is True and pos["observed_at"]
    assert "blocks" in kinds
    blocks = next(d for e, d in events if e == "blocks")
    assert blocks["samples"] == samples
    assert blocks["blocks_collected"] == 2  # frontier of the current play (D-503), not row length
    device_routes._wf_sessions.clear()


def test_d506_heartbeat_without_samples_publishes_only_position(db, event, song, device, monkeypatch):
    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    db.commit()
    # no waveform delta without samples; D-630: the first beat is a song change, so the
    # dedicated track_change SSE event is published in addition to the position event
    assert [e for e, _ in events] == ["track_change", "position"]
    device_routes._wf_sessions.clear()


# --- D-508 (aendert D-503/D-498): a repeat of the same song resets the play frontier ---


def test_d508_repeat_of_same_song_resets_play_frontier(db, event, song, device, monkeypatch):
    import asyncio as _asyncio

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    # a COMPLETE recording already exists (100 blocks = the full 10 s song)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    # play 1 starts (song change) and delivers blocks up to index 90
    device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 9000}, samples=[[89, [0.2, 0.2]], [90, [0.6, 0.6]]]), db=db, x_device_token="tok")
    db.commit()
    res = _asyncio.run(public_routes.public_status(db=db))
    assert res["current"]["waveform_blocks_collected"] == 91  # frontier of play 1
    # seamless repeat: same (playing, title, artist) key, position jumps back 9000 -> 200 (> 5 s)
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 200}, samples=[[2, [0.7, 0.7]]]), db=db, x_device_token="tok")
    db.commit()
    res = _asyncio.run(public_routes.public_status(db=db))
    # D-508: the frontier reset - block 2 of the NEW play -> 3, not the old play's 91
    assert res["current"]["waveform_blocks_collected"] == 3
    # the previous play of this track was ended and counted (D-497 recording_plays)
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.recording_plays == 1
    # a small backward jump (50 ms, report jitter) must NOT reset the frontier
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 150}), db=db, x_device_token="tok")
    db.commit()
    res = _asyncio.run(public_routes.public_status(db=db))
    assert res["current"]["waveform_blocks_collected"] == 3, "small backward jump must not reset the play frontier"
    device_routes._wf_sessions.clear()


# --- D-509 (aendert D-506): SSE position events carry the track identity ---


def test_d509_position_event_carries_track_identity(db, event, song, device, monkeypatch):
    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    db.commit()
    pos = next(d for e, d in events if e == "position")
    assert pos["spotify_track_id"] == "trk-rec" and pos["song_id"] == song.id
    # an unmatched title (song not in the queue) -> null identity, no crash
    events.clear()
    device_routes.heartbeat(_beat({"playing": True, "title": "Unbekannt", "artist": "Niemand", "position_ms": 500}), db=db, x_device_token="tok")
    db.commit()
    pos = next(d for e, d in events if e == "position")
    assert pos["spotify_track_id"] is None and pos["song_id"] is None
    device_routes._wf_sessions.clear()


async def test_d509_sse_snapshot_carries_track_identity(db, event, song, device, monkeypatch):
    import asyncio as _asyncio

    _daemon_mode(monkeypatch)
    device.last_report_json = json.dumps({"playback": PLAYING, "audio_devices": [], "loopback_available": True})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    resp = await public_routes.public_status_stream(db=db)
    it = resp.body_iterator.__aiter__()
    try:
        first = await _asyncio.wait_for(it.__anext__(), timeout=2)
        assert "event: snapshot" in first
        snap = json.loads(first.split("data: ", 1)[1].strip())
        assert snap["spotify_track_id"] == "trk-rec" and snap["song_id"] == song.id
    finally:
        await resp.body_iterator.aclose()


# --- D-519 removed D-505/D-511: the backend no longer estimates BPM from RMS blocks
# (estimate_bpm, backfill_bpm and their fixtures/tests are gone; the daemon evaluates
# key/BPM from the PCM - see daemon/tests/test_analysis.py) ---


# --- D-516: waveform_record pushed actively per /command on a play start ---


def test_d516_heartbeat_pushes_record_request_on_play_start(db, event, song, device, monkeypatch):
    from app.scheduler import jobs

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    pushes = []
    monkeypatch.setattr(jobs, "request_waveform_record_push", lambda *a: pushes.append(a) or True)
    # no recording row -> needs_recording -> record_request; song change -> push
    device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    db.commit()
    assert len(pushes) == 1 and pushes[0][0] == device.id
    assert pushes[0][1]["spotify_track_id"] == "trk-rec" and pushes[0][1]["mode"] == "initial" and "duration_ms" in pushes[0][1]
    # same song again (no play start) -> heartbeat refreshes the field but no new push
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 9000}), db=db, x_device_token="tok")
    db.commit()
    assert len(pushes) == 1, f"D-516: no push without a play start: {pushes}"
    # repeat (position jumps back > 5 s, D-508) counts as a play start -> push again
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 200}), db=db, x_device_token="tok")
    db.commit()
    assert len(pushes) == 2, f"D-516: repeat play start must push again: {pushes}"
    device_routes._wf_sessions.clear()


def test_d517_full_song_heartbeat_samples_complete_waveform_stable_across_reload(db, event, song, device, monkeypatch):
    """D-517 regression (end-to-end with a mocked daemon): heartbeat samples fed over
    the full song duration must land completely in the recording; /api/public/waveforms
    then serves the full block count, and a repeated call (reload simulation) returns
    the identical, complete waveform."""
    _daemon_mode(monkeypatch)
    from app.scheduler import jobs

    monkeypatch.setattr(jobs, "request_waveform_record_push", lambda *a: False)  # isolate the heartbeat path
    duration_ms = song.duration_ms  # 10000 -> 100 blocks of 100 ms
    n_blocks = duration_ms // 100
    # 0.5 s beats, 5 blocks each, varying (non-flat, non-silent) levels
    for i in range(1, n_blocks // 5 + 1):
        pos = i * 500
        samples = [[b, [0.1 + 0.5 * (b % 10) / 9, 0.1 + 0.5 * (b % 7) / 6]] for b in range((i - 1) * 5, i * 5)]
        res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": pos}, samples=samples), db=db, x_device_token="tok")
        db.commit()
        assert isinstance(res.get("waveform_ack"), int)
        assert res["waveform_ack"] == i * 5 - 1
    # stop beat finalizes the play
    device_routes.heartbeat(_beat({**PLAYING, "playing": False, "position_ms": duration_ms}), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, song.spotify_track_id)
    assert row is not None and row.status == "complete"
    assert len(wr._load_blocks(row)) == n_blocks
    # reload simulation: the waveforms endpoint serves the complete block count twice
    r1 = public_routes.public_waveforms(ids=song.spotify_track_id, db=db)
    r2 = public_routes.public_waveforms(ids=song.spotify_track_id, db=db)
    assert len(r1["waveforms"][song.spotify_track_id]) == n_blocks
    assert sum(1 for v in r1["waveforms"][song.spotify_track_id] if v is not None) == n_blocks
    assert r2["waveforms"][song.spotify_track_id] == r1["waveforms"][song.spotify_track_id]


def test_d521_heartbeat_latency_ms_flows_to_sse_position_and_status(db, event, song, device, monkeypatch):
    """D-521: the heartbeat's position_ts/rtt_ms/offset_ms produce a per-beat transport
    delay (latency_ms) that is published with the SSE position event and exposed in the
    public status current block."""
    import asyncio as _asyncio
    import time as _time

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    device_routes._last_latency_ms.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    beat = _beat(PLAYING)
    # position observed 350 ms ago (daemon clock), RTT 40 ms, no clock offset
    beat["position_ts"] = _time.time() - 0.350
    beat["rtt_ms"] = 40.0
    beat["offset_ms"] = 0.0
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    pos = next(d for e, d in events if e == "position")
    assert pos["latency_ms"] is not None
    # expected: ~350 ms one-way minus half RTT (20 ms) -> ~330 ms, clamped >= 0
    assert 250 <= pos["latency_ms"] <= 420, pos["latency_ms"]
    assert "position_ts" not in json.loads(device.last_report_json)  # popped, not stored in the report
    res = _asyncio.run(public_routes.public_status(db=db))
    assert res["current"]["latency_ms"] is not None and abs(res["current"]["latency_ms"] - pos["latency_ms"]) < 1
    # no latency fields -> no latency_ms anywhere (backward compatible)
    device_routes._last_latency_ms.clear()
    events.clear()
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 4000}), db=db, x_device_token="tok")
    db.commit()
    pos2 = next(d for e, d in events if e == "position")
    assert pos2["latency_ms"] is None
    device_routes._wf_sessions.clear()
    device_routes._last_latency_ms.clear()


# --- D-522: waveform recording completion (reported: recording stops after ~3 blocks) ---
#
# Root cause: the A3 noise clause (p90-p10 <= 0.03 AND mean >= 0.03) classified loud
# mastered songs (small but nonzero 100 ms RMS dynamic range) as "flat noise" and
# discarded the COMPLETE play at play end (0 of N blocks kept, plays not counted);
# additionally full_revalidation held all samples in the session only - no merge, no
# waveform_ack, no SSE blocks delta until play end, so no new bars reached the cards.
# Fixes: NOISE_DYN_RANGE tightened to 0.01 (only essentially flat loud signals count as
# noise), every mode merges/acks/publishes live, invalidated rows reset at recording start.

D522_BLOCKS = 250  # 25 s song -> 250 blocks of 100 ms
D522_DURATION_MS = D522_BLOCKS * 100


def _d522_mastered(b: int) -> list[float]:
    """Loud mastered level profile: mean ~0.5, p90-p10 = 0.02 (above the new 0.01 noise
    threshold, at/below the old 0.03 one)."""
    return [0.5 + 0.01 * (b % 3), 0.5 + 0.01 * (b % 3)]


def _d522_play(db, device, n_blocks=D522_BLOCKS, step=5, sample_fn=_d522_mastered, only_missing=False):
    """Simulate one full play: 0.5 s beats with `step` new blocks each (daemon at 10
    blocks/s), then the stop beat. only_missing=True emulates the daemon's
    partial_refetch target filter (only the missing_blocks raster indices, D-594)."""
    device_routes._wf_sessions.clear()
    for i in range(1, n_blocks // step + 1):
        pos = i * step * 100
        if only_missing:
            missing = wr.missing_blocks(db, 1, "trk-rec", pos // 100)
            samples = [[b, sample_fn(b)] for b in missing]
        else:
            samples = [[b, sample_fn(b)] for b in range((i - 1) * step, i * step)]
        device_routes.heartbeat(_beat({**PLAYING, "position_ms": pos}, samples=samples), db=db, x_device_token="tok")
        db.commit()
    device_routes.heartbeat(_beat({**PLAYING, "playing": False, "position_ms": n_blocks * 100}), db=db, x_device_token="tok")
    db.commit()
    device_routes._wf_sessions.clear()


def _d522_song(db, event):
    s = Song(event_id=event.id, spotify_track_id="trk-rec", title="Testlied", artist="Künstler",
             duration_ms=D522_DURATION_MS, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
             position_in_playlist=1)
    db.add(s)
    db.commit()
    return s


def test_d522_full_play_initial_mastered_levels_complete(db, event, device, monkeypatch):
    """initial mode, mastered (flat loud) levels: the play must NOT be discarded - at
    play end >= 95% of the 250 blocks are merged and the status is complete."""
    _daemon_mode(monkeypatch)
    _d522_song(db, event)
    assert not wr.is_silent_or_noise([0.5 + 0.01 * (b % 3) for b in range(D522_BLOCKS)])
    _d522_play(db, device)
    row = wr.get_recording(db, event.id, "trk-rec")
    blocks = wr._load_blocks(row)
    assert len(blocks) >= 0.95 * D522_BLOCKS, f"initial mastered play discarded: {len(blocks)}/{D522_BLOCKS}"
    assert row.status in ("complete", "partial") and row.status == "complete"
    assert row.recording_plays == 1  # the play counts (not silent/noise)


def test_d522_full_play_full_revalidation_merges_live_and_acks(db, event, device, monkeypatch):
    """full_revalidation (row with recording_plays=1): samples must merge into the row
    DURING the play (live wave + waveform_ack + SSE blocks delta), and at play end
    >= 95% of the 250 blocks are stored with a correct status."""
    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    _d522_song(db, event)
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    # play 1 -> partial with 100 blocks, plays = 1
    wr.merge_samples(db, event.id, "trk-rec", D522_DURATION_MS, [[i, [0.5, 0.5]] for i in range(100)])
    wr.finalize_recording(db, event.id, "trk-rec", D522_DURATION_MS)
    wr.get_recording(db, event.id, "trk-rec").recording_plays = 1
    db.commit()
    device_routes._wf_sessions.clear()
    # play 2 starts (song change) and delivers blocks 100..124 (beyond the stored 0..99)
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 12500}, samples=[[b, _d522_mastered(b)] for b in range(100, 125)]), db=db, x_device_token="tok")
    db.commit()
    assert res["waveform_record_requested"]["mode"] == "full_revalidation"
    assert isinstance(res.get("waveform_ack"), int) and res["waveform_ack"] == 124, "full_revalidation must ack during the play"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert len(wr._load_blocks(row)) >= 125, "full_revalidation must merge live during the play (100 old + 25 new)"
    blocks_events = [d for e, d in events if e == "blocks"]
    assert blocks_events and blocks_events[-1]["blocks_collected"] == 125, "SSE blocks delta must be published during the play"
    # finish the play (remaining blocks), then stop
    for i in range(26, D522_BLOCKS // 5 + 1):
        pos = i * 500
        samples = [[b, _d522_mastered(b)] for b in range((i - 1) * 5, i * 5)]
        device_routes.heartbeat(_beat({**PLAYING, "position_ms": pos}, samples=samples), db=db, x_device_token="tok")
        db.commit()
    device_routes.heartbeat(_beat({**PLAYING, "playing": False, "position_ms": D522_DURATION_MS}), db=db, x_device_token="tok")
    db.commit()
    device_routes._wf_sessions.clear()
    row = wr.get_recording(db, event.id, "trk-rec")
    blocks = wr._load_blocks(row)
    assert len(blocks) >= 0.95 * D522_BLOCKS, f"full_revalidation end: {len(blocks)}/{D522_BLOCKS}"
    assert row.status in ("complete", "partial") and row.status == "complete"
    assert row.recording_plays == 2


def test_d522_full_play_partial_refetch_fills_gaps(db, event, device, monkeypatch):
    """partial_refetch (row with recording_plays=2 and gaps): the daemon captures only
    the missing blocks of the sweeping window; at play end >= 95% of the 250 expected
    blocks are merged and the status is correct."""
    _daemon_mode(monkeypatch)
    _d522_song(db, event)
    now = to_iso(datetime.now(timezone.utc))
    seed_blocks = {i: [0.5, 0.5] for i in range(D522_BLOCKS) if i % 25 not in (7, 13)}  # 20 gaps
    db.add(TrackWaveformRecording(event_id=event.id, spotify_track_id="trk-rec",
                                  seconds=json.dumps({str(k): v for k, v in seed_blocks.items()}),
                                  duration_ms=D522_DURATION_MS, status="partial", block_ms=100,
                                  recording_plays=2, created_at=now, updated_at=now))
    db.commit()
    _d522_play(db, device, only_missing=True)
    row = wr.get_recording(db, event.id, "trk-rec")
    blocks = wr._load_blocks(row)
    assert len(blocks) >= 0.95 * D522_BLOCKS, f"partial_refetch end: {len(blocks)}/{D522_BLOCKS}"
    assert row.status in ("complete", "partial") and row.status == "complete"
    assert row.recording_plays == 3


def test_d522_invalidated_row_reset_at_recording_start(db, event, song, device, monkeypatch):
    """D-522 (error 4): when a new recording of an invalidated song begins, the old wave
    is dropped immediately - recordings_map stops serving it and only the new blocks
    appear afterwards (no reload needed)."""
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    import asyncio

    from app.routes import admin_playlist as ap

    asyncio.run(ap.invalidate_song_waveform(song.id, db=db, actor=_actor(db)))
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").status == "invalidated"
    # the old wave is still served while no new recording has started (D-487)
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert len(res["waveforms"]["trk-rec"]) == 100
    # a play of the song starts (song change to playing) -> the row resets at once
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    device_routes._wf_sessions.clear()
    device_routes.heartbeat(_beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100}), db=db, x_device_token="tok")
    db.commit()
    device_routes.heartbeat(_beat({"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 100}, samples=[[0, [0.9, 0.9]], [1, [0.8, 0.8]]]), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "growing", f"invalidated row must reset to growing at recording start: {row.status}"
    assert wr._load_blocks(row) == {0: [0.9, 0.9], 1: [0.8, 0.8]}, "only the new blocks stay, the old wave is gone"
    # growing rows are not served by the complete read path -> the card cannot show old bars
    res = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert "trk-rec" not in res["waveforms"] or res["waveforms"]["trk-rec"] in ([], None)
    live = wr.live_waveform(db, event.id, "trk-rec")
    assert live["values"] == {"0": [0.9, 0.9], "1": [0.8, 0.8]}
    device_routes._wf_sessions.clear()


def test_d522_noise_threshold_keeps_mastered_keeps_flat_noise(db, event, song):
    # essentially flat loud signal -> still noise (p90-p10 = 0 <= 0.01)
    assert wr.is_silent_or_noise([0.5] * 100)
    # mastered profile p90-p10 = 0.02 > 0.01 -> NOT noise anymore (old threshold 0.03 discarded it)
    assert not wr.is_silent_or_noise([0.5 + 0.01 * (i % 3) for i in range(100)])
    # just above the threshold (p90-p10 = 1/64 > 0.01) -> kept
    assert not wr.is_silent_or_noise([0.5, 0.5 + 1 / 64] * 50)
    # dynamics above the threshold -> kept
    assert not wr.is_silent_or_noise([0.3 + 0.5 * ((i % 10) / 9) for i in range(100)])


# --- D-524: daemon end-of-song analysis (final_analysis) lands on the previous song's row ---


def test_d524_final_analysis_stored_on_previous_song_row(db, event, song, device, monkeypatch):
    """The beat that observes the track change carries final_analysis (evaluated from the
    full song accumulation); the backend stores it on the PREVIOUS song's recording row."""
    _daemon_mode(monkeypatch)
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    device_routes._wf_sessions.clear()
    # t1 plays (row created via a sample), then the beat with the track change to t2 carries
    # the final evaluated values of t1
    device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]]]), db=db, x_device_token="tok")
    db.commit()
    beat = _beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    beat["final_analysis"] = {"track_key": 9, "track_mode": 0, "bpm": 128.5}
    res = device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 9 and row.track_mode == 0 and abs(row.bpm - 128.5) < 1e-6, "final_analysis must land on the previous song's row"
    assert "final_analysis" not in json.loads(device.last_report_json)  # popped, not kept in the report
    # the new song's row does NOT get the previous song's final values
    row2 = wr.get_recording(db, event.id, "trk-other")
    assert row2 is None or (row2.track_key is None and row2.bpm is None)
    device_routes._wf_sessions.clear()


# --- D-525: get_state() duration is part of the measured end-to-end latency ---


def test_d525_get_state_ms_extends_measured_latency(db, event, song, device, monkeypatch):
    """D-525: a simulated get_state() duration of 400 ms must raise the measured latency
    by 400 +- 50 ms (the position was observed during the call)."""
    import time as _time

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    device_routes._last_latency_ms.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))

    def beat(**extra):
        b = _beat(PLAYING)
        b["position_ts"] = _time.time() - 0.100
        b["rtt_ms"] = 20.0
        b["offset_ms"] = 0.0
        b.update(extra)
        return b

    device_routes.heartbeat(beat(), db=db, x_device_token="tok")
    db.commit()
    base = next(d for e, d in events if e == "position")["latency_ms"]
    assert base is not None and 50 <= base <= 200, f"baseline ~90 ms expected: {base}"
    events.clear()
    device_routes.heartbeat(beat(get_state_ms=400.0), db=db, x_device_token="tok")
    db.commit()
    with_gs = next(d for e, d in events if e == "position")["latency_ms"]
    assert abs((with_gs - base) - 400.0) <= 50.0, f"D-525: +400 ms get_state must add 400 +- 50 ms: {base} -> {with_gs}"
    assert "get_state_ms" not in json.loads(device.last_report_json)
    device_routes._wf_sessions.clear()
    device_routes._last_latency_ms.clear()


# --- D-527: recording completeness - leading blocks stored + read-only diagnostic endpoint ---


def test_d527_full_play_stores_leading_blocks(db, event, device, monkeypatch):
    """D-527: the simulated uninterrupted play over 250 blocks must store the LEADING
    blocks 0..9 as well (the daemon-side warm-capture fix delivers them from index 0;
    the backend must keep them)."""
    _daemon_mode(monkeypatch)
    _d522_song(db, event)
    _d522_play(db, device)
    row = wr.get_recording(db, event.id, "trk-rec")
    blocks = wr._load_blocks(row)
    missing_lead = sorted(set(range(10)) - set(blocks))
    assert not missing_lead, f"D-527: leading blocks missing: {missing_lead}"
    assert len(blocks) >= 0.95 * D522_BLOCKS


def test_d527_diagnose_recordings_reports_gaps_and_counts(db, event, song):
    """D-527: read-only diagnostic per recording row of the active event - status, plays,
    stored vs expected blocks and the missing intervals (inclusive)."""
    seed = {i: [0.5, 0.5] for i in range(100) if i not in (7, 8, 42)}
    now = to_iso(datetime.now(timezone.utc))
    db.add(TrackWaveformRecording(event_id=event.id, spotify_track_id="trk-rec",
                                  seconds=json.dumps({str(k): v for k, v in seed.items()}),
                                  duration_ms=10000, status="partial", block_ms=100,
                                  recording_plays=2, created_at=now, updated_at=now))
    db.commit()
    diag = wr.diagnose_recordings(db, event.id)
    assert len(diag) == 1
    d = diag[0]
    assert d["spotify_track_id"] == "trk-rec" and d["status"] == "partial" and d["recording_plays"] == 2
    assert d["blocks_stored"] == 97 and d["blocks_expected"] == 100
    assert d["missing_intervals"] == [[7, 8], [42, 42]], d
    # full row -> no missing intervals
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in (7, 8, 42)])
    db.commit()
    d2 = wr.diagnose_recordings(db, event.id)[0]
    assert d2["blocks_stored"] == 100 and d2["missing_intervals"] == []


def test_d527_diagnose_endpoint_serves_report_and_requires_permission(api_client):
    import asyncio

    from app.routes import admin_playlist as ap

    c, db, event, song = api_client
    now = to_iso(datetime.now(timezone.utc))
    db.add(TrackWaveformRecording(event_id=event.id, spotify_track_id="trk-rec",
                                  seconds=json.dumps({str(i): [0.5, 0.5] for i in range(50)}),
                                  duration_ms=10000, status="partial", block_ms=100,
                                  recording_plays=1, created_at=now, updated_at=now))
    db.commit()
    # not logged in -> 401
    r = c.get("/api/admin/playlist/recordings/diagnose")
    assert r.status_code == 401
    # plain user without playlist.view -> 403
    r = c.post("/api/auth/login", json={"username": "plain", "password": "user-password-123"})
    assert r.status_code == 200
    r = c.get("/api/admin/playlist/recordings/diagnose")
    assert r.status_code == 403
    # admin -> the report
    r = c.post("/api/auth/login", json={"username": "adm", "password": "admin-password-123"})
    assert r.status_code == 200
    r = c.get("/api/admin/playlist/recordings/diagnose")
    assert r.status_code == 200
    body = r.json()
    assert body["event_id"] == event.id and len(body["recordings"]) == 1
    rec = body["recordings"][0]
    assert rec["spotify_track_id"] == "trk-rec" and rec["blocks_stored"] == 50 and rec["blocks_expected"] == 100
    assert rec["missing_intervals"] == [[50, 99]]
    # direct route call agrees
    res = asyncio.run(ap.diagnose_waveform_recordings(db=db, actor=_actor(db)))
    assert res["recordings"] == body["recordings"]


# --- D-531: waveform recording lifecycle fixes (frozen rows re-record, key/BPM reset, restart mid-play) ---


def _invalidated_row(db, event, track_id="trk-rec", plays=3):
    row = TrackWaveformRecording(
        event_id=event.id, spotify_track_id=track_id, seconds=json.dumps({"0": [0.5, 0.5], "1": [0.6, 0.6]}),
        duration_ms=10000, status="invalidated", block_ms=100, recording_plays=plays, revalidation_pending=0,
        track_key=4, track_mode=1, bpm=123.0,
        created_at=to_iso(datetime.now(timezone.utc)), updated_at=to_iso(datetime.now(timezone.utc)),
    )
    db.add(row)
    db.commit()
    return row


def test_d531_reset_clears_plays_pending_and_analysis_values(db, event, song):
    """D-531 (Fehler 3+4): the rerecord reset must clear recording_plays and
    revalidation_pending (so recording_mode is "initial" again, not frozen) and the
    daemon-reported track_key/track_mode/bpm of the OLD wave."""
    row = _invalidated_row(db, event, plays=3)
    assert wr.recording_mode(row) == "initial"  # invalidated -> initial
    assert wr.reset_recording_for_rerecord(db, event.id, "trk-rec") is True
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "growing" and row.seconds == "{}"
    assert row.recording_plays == 0 and row.revalidation_pending == 0
    assert wr.recording_mode(row) == "initial"  # not frozen despite the former plays=3
    assert row.track_key is None and row.track_mode is None and row.bpm is None
    # a non-invalidated row is not touched
    row.status = "complete"
    db.commit()
    assert wr.reset_recording_for_rerecord(db, event.id, "trk-rec") is False


def test_d531_invalidated_frozen_row_sends_initial_request_and_grows(db, event, song, device, monkeypatch):
    """D-531 (Fehler 4): an invalidated row with recording_plays >= 3 used to stay
    frozen after the reset (recording_mode None -> no record request). After the reset
    the record request with mode "initial" goes out in the SAME beat and the new
    recording grows from block 0."""
    _daemon_mode(monkeypatch)
    _invalidated_row(db, event, plays=3)
    # while invalidated (before the first play) the old key/bpm stay served (D-495)
    assert wr.recordings_keys(db, event.id, ["trk-rec"])["trk-rec"] == {"key": 4, "mode": 1}
    assert wr.recordings_bpm(db, event.id, ["trk-rec"])["trk-rec"] == 123.0
    # play start of the invalidated song (first beat: song_changed vs empty previous report)
    res = device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    req = res["waveform_record_requested"]
    assert req["spotify_track_id"] == "trk-rec" and req["mode"] == "initial"
    db.expire_all()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "growing" and row.seconds == "{}"
    assert row.recording_plays == 0 and row.revalidation_pending == 0
    # Fehler 3: old analysis values are gone after the first play, until the daemon re-estimates
    assert row.track_key is None and row.track_mode is None and row.bpm is None
    assert wr.recordings_keys(db, event.id, ["trk-rec"])["trk-rec"] is None
    assert wr.live_waveform(db, event.id, "trk-rec")["bpm"] is None
    # the recording grows with the new samples
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 5000}, samples=[[50, [0.7, 0.7]], [51, [0.8, 0.8]]]), db=db, x_device_token="tok")
    assert res["waveform_ack"] == 51
    assert res["waveform_record_requested"]["mode"] == "initial"
    db.expire_all()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr._load_blocks(row) == {50: [0.7, 0.7], 51: [0.8, 0.8]}
    assert row.status == "growing"


def test_d531_restart_mid_play_rebuilds_session(db, event, song, device, monkeypatch):
    """D-531 (Fehler 2): after a backend restart mid-play (_wf_sessions lost) the first
    beat of the still-running play rebuilds the session - frontier/blocks_collected
    follow again, the ack/delta path works and the play is counted at its end."""
    _daemon_mode(monkeypatch)
    # beat 1: play starts, session opens, blocks 0..9 delivered
    res = device_routes.heartbeat(_beat(PLAYING, samples=[[b, [0.5, 0.5]] for b in range(10)]), db=db, x_device_token="tok")
    assert res["waveform_ack"] == 9
    assert res["waveform_record_requested"]["mode"] == "initial"
    assert device_routes._wf_sessions[(event.id, "trk-rec")]["frontier"] == 10
    # simulate the backend restart: in-memory sessions are gone, the DB row survives
    device_routes._wf_sessions.clear()
    # beat 2: same song still playing (no song change), new samples arrive -> the first
    # beat rebuilds the session from the row state
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 2100}, samples=[[20, [0.6, 0.6]], [21, [0.7, 0.7]]]), db=db, x_device_token="tok")
    assert res["waveform_ack"] == 21
    sess = device_routes._wf_sessions[(event.id, "trk-rec")]
    assert sess["frontier"] == 22  # rebuilt session tracks the play frontier again
    assert sess["mode"] == "initial"
    assert 20 in sess["new"] and 21 in sess["new"]
    db.expire_all()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr._load_blocks(row)[20] == [0.6, 0.6] and wr._load_blocks(row)[21] == [0.7, 0.7]
    # the play is counted when it ends (stop; A3: these levels are not silent)
    device_routes.heartbeat(_beat({"playing": False, "title": "Testlied", "artist": "Künstler", "position_ms": 9000}), db=db, x_device_token="tok")
    db.expire_all()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.recording_plays == 1
    assert row.status in ("partial", "complete")  # finalized at play end


# --- D-534: coverage semantics, mode tree from the block bestand, gap refetch ---


def test_d534_finalize_mid_song_recording_not_complete(db, event, song):
    """D-534: a recording started mid-song (blocks 50..99 of 100 expected) is NOT
    complete even though 50 blocks * 100 ms would cover half the duration count-wise;
    blocks above the raster are irrelevant for the rating."""
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(50, 100)])
    status = wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert status == "partial"
    assert wr.get_recording(db, event.id, "trk-rec").status == "partial"
    assert wr.needs_recording(db, event.id, "trk-rec") is True  # missing blocks -> record again
    # extra blocks above the raster do not complete the row either
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[150, [0.5, 0.5]], [200, [0.5, 0.5]]])
    assert wr.finalize_recording(db, event.id, "trk-rec", 10000) == "partial"
    # full raster (plus an above-raster block) -> complete
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(50)])
    assert wr.finalize_recording(db, event.id, "trk-rec", 10000) == "complete"
    db.commit()
    assert not wr.needs_recording(db, event.id, "trk-rec")


def test_d534_duration_zero_or_negative_never_complete(db, event, song):
    wr.merge_samples(db, event.id, "trk-rec", 0, [[i, [0.5, 0.5]] for i in range(100)])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.expected_block_count(row.duration_ms, row.block_ms) == 0
    assert wr.coverage_of(row) == 0.0 and not wr.is_complete(row)
    assert wr.finalize_recording(db, event.id, "trk-rec", 0) == "partial"
    db.commit()


def test_d534_gap_refetch_request_despite_plays_ge_3(db, event, song, device, monkeypatch):
    """D-534: plays >= 3 with coverage >= 0.98 (no pending) -> the record request is a gap
    refetch (partial_refetch transport with missing_blocks), never frozen, and a row
    damaged after 'complete' falls back to it automatically."""
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    now = to_iso(datetime.now(timezone.utc))
    seed = {i: [0.5, 0.5] for i in range(100) if i != 42}  # 99 of 100 -> coverage 0.99
    db.add(TrackWaveformRecording(event_id=event.id, spotify_track_id="trk-rec",
                                  seconds=json.dumps({str(k): v for k, v in seed.items()}),
                                  duration_ms=10000, status="partial", block_ms=100,
                                  recording_plays=3, revalidation_pending=0, created_at=now, updated_at=now))
    db.commit()
    res = device_routes.heartbeat(_beat(PLAYING), db=db, x_device_token="tok")
    db.commit()
    req = res["waveform_record_requested"]
    assert req["mode"] == "partial_refetch"  # gap refetch despite plays == 3
    # D-594: stored blocks 0..99 except 42 of raster 0..99 -> only 42 is missing
    assert req["missing_blocks"] == [42]
    # same after a formerly complete row was damaged by discard_blocks
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[42, [0.5, 0.5]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").status == "complete"
    assert "waveform_record_requested" not in device_routes.heartbeat(_beat({**PLAYING, "position_ms": 500}), db=db, x_device_token="tok")
    wr.discard_blocks(db, event.id, "trk-rec", [7, 8])
    db.commit()
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 500}), db=db, x_device_token="tok")
    req = res["waveform_record_requested"]
    assert req["mode"] == "partial_refetch" and 7 in req["missing_blocks"] and 8 in req["missing_blocks"]
    device_routes._wf_sessions.clear()


def test_d534_three_plays_with_defined_gaps_reach_98_percent(db, event, song, device, monkeypatch):
    """D-534 guarantee invariant: three simulated plays with one lost block each still
    reach >= 98% coverage (each play refetches the open gaps via the forward window)."""
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    song.duration_ms = 20000  # 200 expected blocks
    db.commit()
    miss = [10, 20, 30]
    for p in range(3):
        # play p loses the cumulative gap set {10, ..., miss[p]} (never delivered)
        samples = [s for s in VARYING(200, base=0.3) if s[0] not in miss[: p + 1]]
        device_routes.heartbeat(_play_beat(pos=0, samples=samples), db=db, x_device_token="tok")
        db.commit()
        device_routes.heartbeat(_play_beat(pos=20000, playing=False), db=db, x_device_token="tok")
        db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.recording_plays == 3
    assert wr.coverage_of(row) >= 0.98, f"D-534: coverage after 3 plays must be >= 0.98: {wr.coverage_of(row)}"
    assert wr.needs_recording(db, event.id, "trk-rec") is True
    device_routes._wf_sessions.clear()


# --- D-535: tonality/BPM lifecycle per mode + measurement history ---


def _d535_row(db, event, blocks=50, duration=10000, plays=1, key=4, mode=1, bpm=120.0):
    now = to_iso(datetime.now(timezone.utc))
    row = TrackWaveformRecording(
        event_id=event.id, spotify_track_id="trk-rec",
        seconds=json.dumps({str(i): [0.5, 0.5] for i in range(blocks)}),
        duration_ms=duration, status="partial", block_ms=100,
        recording_plays=plays, revalidation_pending=0,
        track_key=key, track_mode=mode, bpm=bpm, created_at=now, updated_at=now,
    )
    db.add(row)
    db.commit()
    return row


def test_d535_full_revalidation_final_analysis_key_change_sets_pending(db, event, song, device, monkeypatch):
    """D-535: full_revalidation play - final_analysis with a DIFFERENT tonality than the
    pre-play baseline -> revalidation_pending, the new values are not stored/merged."""
    _daemon_mode(monkeypatch)
    _d535_row(db, event, plays=1, key=4, mode=1, bpm=120.0)
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    device_routes._wf_sessions.clear()
    # play starts (session opens, baseline snapshot key=4/mode=1/bpm=120), live value overwrites the row
    res = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 0}, samples=[[i, [0.5, 0.5]] for i in range(50)]), db=db, x_device_token="tok")
    assert res["waveform_record_requested"]["mode"] == "full_revalidation"
    beat = _beat({**PLAYING, "position_ms": 5000})
    beat["track_key"] = 9
    beat["track_mode"] = 0
    beat["bpm"] = 121.0  # live update during the play (allowed, D-524 unchanged)
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    # track change beat carries the final analysis of the previous song: tonality changed
    beat = _beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    beat["final_analysis"] = {"track_key": 9, "track_mode": 0, "bpm": 121.0}
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.revalidation_pending == 1  # tonality differs from the baseline -> pending
    assert row.track_key == 9 and row.track_mode == 0  # live value already stored during the play
    assert abs(row.bpm - 121.0) < 1e-6  # live value stays, final value NOT merged (deviation vs baseline key changed)
    assert wr._load_history(row)["bpm"] == []  # nothing merged into the history
    assert wr.recording_mode(row) == "full_revalidation"  # pending -> renewed full revalidation
    device_routes._wf_sessions.clear()


def test_d547_full_revalidation_final_analysis_bpm_merges_instead_of_threshold(db, event, song, device, monkeypatch):
    """D-547 (aendert D-535): a BPM deviation vs the pre-play baseline no longer sets
    pending - the final BPM enters the history (seeded with the baseline) and the row
    takes the merged mean. The baseline is still the session-opening snapshot (live
    updates during the play do not falsify the seeding)."""
    _daemon_mode(monkeypatch)
    _d535_row(db, event, plays=1, key=4, mode=1, bpm=120.0)
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    device_routes._wf_sessions.clear()
    device_routes.heartbeat(_beat(PLAYING, samples=[[i, [0.5, 0.5]] for i in range(50)]), db=db, x_device_token="tok")
    # live BPM update during the play (row now 118) - the baseline stays 120
    beat = _beat({**PLAYING, "position_ms": 5000})
    beat["bpm"] = 118.0
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    beat = _beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    beat["final_analysis"] = {"track_key": 4, "track_mode": 1, "bpm": 124.5}  # dev vs baseline 120 = 4.5 (was > 3 before D-547)
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.revalidation_pending == 0  # D-547: BPM deviation never sets pending
    assert abs(row.bpm - 122.25) < 1e-6  # mean of seeded baseline 120 and final 124.5
    assert wr._load_history(row)["bpm"] == [120.0, 124.5]  # seeded from the BASELINE, not the live 118
    device_routes._wf_sessions.clear()


def test_d535_final_analysis_mean_then_median_and_thresholds(db, event, song):
    """D-535 unit lifecycle of apply_final_analysis (full_revalidation): small BPM
    deviation vs the pre-play baseline -> 2nd measurement mean, 3rd median; deviation
    > 3 or a tonality change -> pending without merge; partial_refetch -> ignored."""
    _d535_row(db, event, plays=1, key=4, mode=1, bpm=120.0)
    baseline = {"track_key": 4, "track_mode": 1, "bpm": 120.0}
    # the row value may have been overwritten live during the play - the baseline decides
    wr.get_recording(db, event.id, "trk-rec").bpm = 118.0
    db.commit()
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 4, "track_mode": 1, "bpm": 122.0}, "full_revalidation", baseline)
    assert res == "merged"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.revalidation_pending == 0
    assert abs(row.bpm - 121.0) < 1e-6  # mean(120, 122) - seeded from the BASELINE, not the live 118
    assert wr._load_history(row)["bpm"] == [120.0, 122.0]
    # next play: the pre-play snapshot is now the merged value 121 - a small deviation
    # against IT merges as the 3rd measurement -> median over all measurements
    baseline2 = {"track_key": 4, "track_mode": 1, "bpm": 121.0}
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 4, "track_mode": 1, "bpm": 123.0}, "full_revalidation", baseline2)
    assert res == "merged"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert abs(row.bpm - 122.0) < 1e-6  # median(120, 122, 123)
    assert wr._load_history(row)["bpm"] == [120.0, 122.0, 123.0]
    # D-547 (aendert D-535): a large BPM deviation no longer sets pending - the value
    # merges as the 4th measurement -> median over all measurements
    baseline3 = {"track_key": 4, "track_mode": 1, "bpm": 122.0}
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 4, "track_mode": 1, "bpm": 130.0}, "full_revalidation", baseline3)
    assert res == "merged"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.revalidation_pending == 0
    assert abs(row.bpm - 122.5) < 1e-6  # median(120, 122, 123, 130)
    assert wr._load_history(row)["bpm"] == [120.0, 122.0, 123.0, 130.0]
    # tonality change -> pending
    row.revalidation_pending = 0
    db.commit()
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 5, "track_mode": 1, "bpm": 122.0}, "full_revalidation", baseline)
    assert res == "pending" and wr.get_recording(db, event.id, "trk-rec").revalidation_pending == 1
    # partial_refetch -> ignored entirely
    row.revalidation_pending = 0
    db.commit()
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 9, "track_mode": 0, "bpm": 999.0}, "partial_refetch", baseline)
    assert res == "ignored"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 4 and row.track_mode == 1 and abs(row.bpm - 122.5) < 1e-6 and row.revalidation_pending == 0  # median(120,122,123,130) per D-547


def test_d535_partial_refetch_ignores_analysis_live_and_final(db, event, song, device, monkeypatch):
    """D-535: partial_refetch (and gap refetch) plays change neither tonality nor BPM -
    live set_analysis values are not stored and not published in the SSE delta, the
    final_analysis at play end is ignored as well; the stored values stay."""
    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    _d535_row(db, event, blocks=50, plays=2, key=4, mode=1, bpm=120.0)
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    # play starts in partial_refetch mode (plays == 2, coverage 0.5); live analysis arrives
    beat = _beat({**PLAYING, "position_ms": 0}, samples=[[i, [0.5, 0.5]] for i in range(50)])
    beat["track_key"] = 9
    beat["track_mode"] = 0
    beat["bpm"] = 999.0
    res = device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    assert res["waveform_record_requested"]["mode"] == "partial_refetch"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 4 and row.track_mode == 1 and abs(row.bpm - 120.0) < 1e-6  # unchanged
    blocks = [d for e, d in events if e == "blocks"]
    assert blocks and "track_key" not in blocks[-1] and "bpm" not in blocks[-1], "SSE delta must not carry analysis values"
    # play end via track change: final_analysis ignored as well
    beat = _beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    beat["final_analysis"] = {"track_key": 9, "track_mode": 0, "bpm": 999.0}
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 4 and row.track_mode == 1 and abs(row.bpm - 120.0) < 1e-6
    assert row.revalidation_pending == 0
    device_routes._wf_sessions.clear()


def test_d535_initial_final_analysis_still_stored(db, event, song, device, monkeypatch):
    """D-535/D-524: initial mode is unchanged - the final_analysis lands on the row."""
    _daemon_mode(monkeypatch)
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    device_routes._wf_sessions.clear()
    device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]]]), db=db, x_device_token="tok")
    db.commit()
    beat = _beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    beat["final_analysis"] = {"track_key": 9, "track_mode": 0, "bpm": 128.5}
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 9 and row.track_mode == 0 and abs(row.bpm - 128.5) < 1e-6
    assert row.revalidation_pending == 0
    device_routes._wf_sessions.clear()


def test_d535_apply_revalidation_mean_then_median_history(db, event, song):
    """D-535/D-548: block re-measurements merge via the per-block history - 2nd measurement
    mean, 3rd median, a large deviation merges as well (D-548: no threshold anymore);
    history persists while coverage < 1.0; pending comes from the still-missing raster."""
    wr.merge_samples(db, event.id, "trk-rec", 20000, [[i, [0.5, 0.5]] for i in range(100)])  # 100 of 200
    db.commit()
    wr.apply_revalidation(db, event.id, "trk-rec", [[i, [0.6, 0.6]] for i in range(100)])  # 2nd measurement
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.recording_values(row)[0] == [0.55, 0.55]  # mean of 0.5 and 0.6
    hist = wr._load_history(row)
    assert hist["blocks"]["0"] == [[0.5, 0.5], [0.6, 0.6]]
    wr.apply_revalidation(db, event.id, "trk-rec", [[i, [0.4, 0.4]] for i in range(100)])  # 3rd measurement
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.recording_values(row)[0] == [0.5, 0.5]  # median of 0.5, 0.6, 0.4
    hist = wr._load_history(row)
    assert len(hist["blocks"]["0"]) == 3
    # large deviation (0.5) merges as the 4th measurement too (D-548) -> median per channel
    wr.apply_revalidation(db, event.id, "trk-rec", [[0, [1.0, 0.0]]])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.recording_values(row)[0] == [0.55, 0.45]  # median of [0.5,0.6,0.4,1.0] / [0.5,0.6,0.4,0.0]
    assert row.revalidation_pending == 1  # 100 of 200 raster still missing (not the deviation)
    assert len(wr._load_history(row)["blocks"]["0"]) == 4


def test_d535_history_cleared_on_complete_reset_and_discard(db, event, song):
    """D-535: the measurement history is dropped when the row reaches coverage 1.0,
    on reset_recording_for_rerecord and for indices removed by discard_blocks."""
    now = to_iso(datetime.now(timezone.utc))
    row = TrackWaveformRecording(event_id=event.id, spotify_track_id="trk-rec",
                                seconds=json.dumps({str(i): [0.5, 0.5] for i in range(99)}),
                                duration_ms=10000, status="partial", block_ms=100, recording_plays=2,
                                analysis_history=json.dumps({"blocks": {"3": [[0.5, 0.5], [0.6, 0.6]]}, "bpm": [120.0, 121.0]}),
                                created_at=now, updated_at=now)
    db.add(row)
    db.commit()
    # merge the last missing block -> coverage 1.0 -> history dropped
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[99, [0.5, 0.5]]])
    db.commit()
    assert wr._load_history(wr.get_recording(db, event.id, "trk-rec")) == {"blocks": {}, "bpm": [], "flags": {}}
    # discard removes the index from the history as well
    wr.merge_samples(db, event.id, "trk-rec", 10000, [])  # keep row
    row = wr.get_recording(db, event.id, "trk-rec")
    row.analysis_history = json.dumps({"blocks": {"3": [[0.5, 0.5]], "7": [[0.4, 0.4]]}, "bpm": [120.0]})
    db.commit()
    wr.discard_blocks(db, event.id, "trk-rec", [3, 7, 42])
    db.commit()
    hist = wr._load_history(wr.get_recording(db, event.id, "trk-rec"))
    assert "3" not in hist["blocks"] and "7" not in hist["blocks"] and hist["bpm"] == [120.0]
    # rerecord reset drops the history of the old wave
    wr.get_recording(db, event.id, "trk-rec").status = "invalidated"
    db.commit()
    assert wr.reset_recording_for_rerecord(db, event.id, "trk-rec") is True
    db.commit()
    assert wr._load_history(wr.get_recording(db, event.id, "trk-rec")) == {"blocks": {}, "bpm": [], "flags": {}}


# --- D-545: the previous track's pending end blocks ride with the change beat ---


def test_d545_prev_samples_merged_into_prev_row_before_finalize(db, event, song, device, monkeypatch):
    """D-545: waveform_samples_prev on the track-change beat is matched via the previous
    playback report and merged into the PREVIOUS track's row BEFORE _end_wf_play runs,
    so the tail counts for revalidation/coverage - a full raster reaches 'complete';
    indices beyond the prev track's raster are dropped; the response acks the prev batch
    and no SSE blocks delta is published for it; the new track's row stays untouched."""
    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    row0 = _d535_row(db, event, blocks=99, plays=1, key=4, mode=1, bpm=120.0)  # 99 of 100 blocks -> full_revalidation
    # stored values match the play's varying profile (a flat profile would read as noise, A3)
    row0.seconds = json.dumps({str(i): VARYING(99)[i][1] for i in range(99)})
    db.commit()
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    # play of trk-rec starts (session opens in full_revalidation mode) with the same varying profile
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 0}, samples=VARYING(99)), db=db, x_device_token="tok")
    db.commit()
    events.clear()
    # track change beat: the daemon's prev batch carries block 99 (the missing tail) plus
    # block 150 (anchor extrapolation beyond the song end - must be dropped)
    beat = _beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    beat["waveform_samples_prev"] = [[99, [0.5, 0.5]], [150, [0.9, 0.9]]]
    res = device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    assert res.get("waveform_ack_prev") is True  # acked although the batch was consumed
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "complete"  # tail filled the raster before finalize
    assert row.recording_plays == 2  # play counted
    assert row.revalidation_pending == 0
    values = wr.recording_values(row)
    assert len(values) == 100  # block 150 did NOT extend the stored wave
    assert values[99] == [0.5, 0.5]
    assert wr._load_history(row) == {"blocks": {}, "bpm": [], "flags": {}}  # cleared at coverage 1.0
    assert wr.get_recording(db, event.id, "trk-other") is None  # new track's row untouched
    assert not [d for e, d in events if e == "blocks"], "no SSE blocks delta for prev samples"
    device_routes._wf_sessions.clear()


def test_d545_prev_samples_for_unknown_prev_title_dropped_and_acked(db, event, song, device, monkeypatch):
    """D-545: the beat before the change had a title that matches no song of the event -
    the prev batch is discarded, still acked."""
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    # first beat plays an unknown title (no Song row matches)
    device_routes.heartbeat(_beat({"playing": True, "title": "Fremd", "artist": "X", "position_ms": 0}), db=db, x_device_token="tok")
    db.commit()
    beat = _beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    beat["waveform_samples_prev"] = [[50, [0.7, 0.7]]]
    res = device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    assert res.get("waveform_ack_prev") is True
    assert wr.get_recording(db, event.id, "trk-other") is None  # nothing merged into the new row
    assert wr.get_recording(db, event.id, "trk-rec") is None
    device_routes._wf_sessions.clear()


def test_d545_prev_redelivery_dedup_per_block_index(db, event, song, device, monkeypatch):
    """D-545: a re-delivered prev batch (lost beat) must not enter the measurement history
    twice - dedup per block index in the session samples; merge itself is first-write-wins."""
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    # 51 of 100 blocks stored (blocks 0..50, varying profile matching the play below) -> full_revalidation
    row0 = _d535_row(db, event, blocks=51, plays=1, key=4, mode=1, bpm=120.0)
    stored = {str(i): VARYING(51)[i][1] for i in range(50)}
    stored["50"] = [0.5, 0.5]
    row0.seconds = json.dumps(stored)
    db.commit()
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    # play delivers blocks 0..49 only (varying, so not A3-noise); block 50 arrives solely via the prev batch
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 0}, samples=VARYING(50)), db=db, x_device_token="tok")
    db.commit()
    # change beat with the already-stored block 50 delivered twice in the batch (re-delivery artifact)
    beat = _beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    beat["waveform_samples_prev"] = [[50, [0.7, 0.7]], [50, [0.7, 0.7]]]
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    # block 50 was stored [0.5,0.5]; ONE re-measurement [0.7,0.7] -> mean [0.6,0.6]; a double
    # delivery would give median([0.5,0.7,0.7]) = [0.7,0.7] - so [0.6,0.6] proves the dedup
    assert wr.recording_values(row)[50] == [0.6, 0.6]
    hist = wr._load_history(row)
    assert hist["blocks"]["50"] == [[0.5, 0.5], [0.7, 0.7]]  # seed + exactly one measurement
    device_routes._wf_sessions.clear()


# --- D-594 (aendert D-546): missing_blocks = ALL missing raster indices, ascending, no cap ---


def test_d594_missing_blocks_no_cap_no_window(db, event, song):
    """D-594: the gaps BELOW the playhead are no longer capped and the forward window is
    gone - every missing raster index is returned, ascending. Payload bound: 2 floats per
    missing block (~3600 floats at 1800 blocks for a 3-minute song)."""
    # present: 0..9, 50..59, 300..399 of raster 0..1999 (200 s song)
    wr.merge_samples(db, event.id, "trk-rec", 200000, [[i, [0.5, 0.5]] for i in range(10)]
                      + [[i, [0.5, 0.5]] for i in range(50, 60)] + [[i, [0.5, 0.5]] for i in range(300, 400)])
    db.commit()
    missing = wr.missing_blocks(db, event.id, "trk-rec", 300)  # legacy current_block ignored
    assert missing == [i for i in range(2000) if not (i < 10 or 50 <= i < 60 or 300 <= i < 400)]
    assert missing == sorted(missing)  # ascending, gaps below AND above the playhead included
    assert 10 in missing and 299 in missing and 400 in missing and 1999 in missing
    # nothing stored at all -> the whole raster, uncapped (old D-546 cap was 200 lead + window)
    wr.merge_samples(db, event.id, "trk-rec3", 200000, [])
    db.commit()
    wr.get_recording(db, event.id, "trk-rec3").seconds = "{}"
    db.commit()
    assert wr.missing_blocks(db, event.id, "trk-rec3", 1000) == list(range(2000))
    # complete row -> nothing missing
    wr.merge_samples(db, event.id, "trk-rec4", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    db.commit()
    assert wr.missing_blocks(db, event.id, "trk-rec4", 100) == []


# --- D-547: BPM converges via the measurement-history median, no hard threshold ---


def test_d547_bpm_median_convergence_without_pending(db, event, song):
    """D-547: full_revalidation final BPM values always merge into the history - 120 vs
    180 (dev 60, was pending before) -> mean 150, no pending; a third value -> median;
    bpm None -> no history entry; tonality change still sets pending."""
    _d535_row(db, event, plays=1, key=4, mode=1, bpm=120.0)
    baseline = {"track_key": 4, "track_mode": 1, "bpm": 120.0}
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 4, "track_mode": 1, "bpm": 180.0}, "full_revalidation", baseline)
    assert res == "merged"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.revalidation_pending == 0  # D-547: BPM deviation never sets pending
    assert abs(row.bpm - 150.0) < 1e-6  # mean of [120, 180]
    assert wr._load_history(row)["bpm"] == [120.0, 180.0]  # seeded with the baseline
    # third measurement -> median over all
    baseline2 = {"track_key": 4, "track_mode": 1, "bpm": 150.0}
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 4, "track_mode": 1, "bpm": 170.0}, "full_revalidation", baseline2)
    assert res == "merged"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert abs(row.bpm - 170.0) < 1e-6  # median(120, 180, 170)
    assert row.revalidation_pending == 0
    assert wr._load_history(row)["bpm"] == [120.0, 180.0, 170.0]
    # bpm None -> no history entry, no pending
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 4, "track_mode": 1, "bpm": None}, "full_revalidation", baseline2)
    assert res == "merged"
    assert wr._load_history(wr.get_recording(db, event.id, "trk-rec"))["bpm"] == [120.0, 180.0, 170.0]
    # tonality change -> still pending, value not stored
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 5, "track_mode": 1, "bpm": 170.0}, "full_revalidation", baseline2)
    assert res == "pending"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.revalidation_pending == 1
    assert row.track_key == 4  # unchanged
    assert wr._load_history(row)["bpm"] == [120.0, 180.0, 170.0]  # unchanged
    # partial_refetch stays ignored
    row.revalidation_pending = 0
    db.commit()
    res = wr.apply_final_analysis(db, event.id, "trk-rec", {"track_key": 9, "track_mode": 0, "bpm": 999.0}, "partial_refetch", baseline)
    assert res == "ignored"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 4 and abs(row.bpm - 170.0) < 1e-6 and row.revalidation_pending == 0


# --- D-548: block values converge via the per-block history median, no hard threshold ---


def test_d548_block_median_convergence_without_pending(db, event, song):
    """D-548 (aendert D-497/D-535, kalibriert nach D-563): deviations stay below the
    D-563 noise gate (0.25) -> no pending, history [stored, new] -> mean; a third
    measurement -> median; a loudness-change sequence converges against a stable
    median instead of looping pending. (Pre-D-563 this test used 0.4 deviations on
    every block, which is exactly the noise pattern the D-563 gate discards.)"""
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])  # full raster
    db.commit()
    # deviation 0.2 on every block (below the D-563 gate) -> merged, NOT pending (full coverage)
    pending = wr.apply_revalidation(db, event.id, "trk-rec", [[i, [0.7, 0.7]] for i in range(100)])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert pending is False  # D-548: deviation no longer sets pending
    assert row.revalidation_pending == 0
    assert wr.recording_values(row)[0] == [0.6, 0.6]  # mean of [0.5,0.5] and [0.7,0.7]
    # history dropped at coverage 1.0 - refill a partial row to check the median path
    wr.merge_samples(db, event.id, "trk-rec2", 20000, [[i, [0.5, 0.5]] for i in range(100)])  # 100 of 200
    db.commit()
    wr.apply_revalidation(db, event.id, "trk-rec2", [[i, [0.7, 0.7]] for i in range(100)])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec2")
    assert wr.recording_values(row)[0] == [0.6, 0.6]  # mean of [0.5,0.5] and [0.7,0.7]
    assert wr._load_history(row)["blocks"]["0"] == [[0.5, 0.5], [0.7, 0.7]]  # seed + one measurement
    assert row.revalidation_pending == 1  # ONLY because 100 of 200 raster are still missing
    # third measurement -> median over all three
    wr.apply_revalidation(db, event.id, "trk-rec2", [[i, [0.4, 0.4]] for i in range(100)])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec2")
    assert wr.recording_values(row)[0] == [0.5, 0.5]  # median(0.5, 0.7, 0.4)
    assert len(wr._load_history(row)["blocks"]["0"]) == 3
    # a loudness-change sequence converges against a stable median instead of looping pending
    wr.apply_revalidation(db, event.id, "trk-rec2", [[0, [0.6, 0.6]]])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec2")
    assert wr.recording_values(row)[0] == [0.55, 0.55]  # median(0.5,0.7,0.4,0.6) = 0.55, stable
    # complete path unchanged: fill the raster -> coverage 1.0 -> not pending, history dropped
    wr.merge_samples(db, event.id, "trk-rec2", 20000, [[i, [0.5, 0.5]] for i in range(100, 200)])
    db.commit()
    wr.apply_revalidation(db, event.id, "trk-rec2", [[0, [0.5, 0.5]]])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec2")
    assert row.revalidation_pending == 0
    assert wr.is_complete(row)
    assert wr._load_history(row) == {"blocks": {}, "bpm": [], "flags": {}}


# --- D-562 (R3): duration-dependent coverage gate ---


def test_d562_min_coverage_gate_edges():
    """D-562: gate is 0.95 below 120000 ms, 0.98 at/above - boundary values exact."""
    assert wr.SHORT_SONG_MS == 120000
    assert wr.SHORT_SONG_COVERAGE_GATE == 0.95
    assert wr.COVERAGE_GATE == 0.98
    assert wr.min_coverage_gate(119999) == 0.95
    assert wr.min_coverage_gate(120000) == 0.98
    assert wr.min_coverage_gate(0) == 0.95  # 0 < 120000 -> short-song gate
    assert wr.min_coverage_gate(None) == 0.98  # unknown duration -> long-song gate
    assert wr.min_coverage_gate(300000) == 0.98


def test_d562_recording_mode_uses_gate(db, event, song):
    """D-562: the plays>=3 gap-refetch branch compares against min_coverage_gate of the
    row's duration - exactly at the gate -> partial_refetch, below -> full_revalidation."""
    now = to_iso(datetime.now(timezone.utc))
    # short song (10 s < 120 s): gate 0.95 - 95 of 100 blocks stored, plays 3
    seed = {i: [0.5, 0.5] for i in range(95)}
    db.add(TrackWaveformRecording(event_id=event.id, spotify_track_id="trk-rec",
                                  seconds=json.dumps({str(k): v for k, v in seed.items()}),
                                  duration_ms=10000, status="partial", block_ms=100,
                                  recording_plays=3, revalidation_pending=0, created_at=now, updated_at=now))
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.coverage_of(row) == 0.95
    assert wr.recording_mode(row) == "partial_refetch"  # exactly 0.95 >= gate 0.95
    wr.discard_blocks(db, event.id, "trk-rec", [0])  # 94 of 100 -> 0.94 < 0.95
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.recording_mode(row) == "full_revalidation"  # below the short-song gate
    # long song (120 s = 1200 blocks): gate 0.98
    seed2 = {i: [0.5, 0.5] for i in range(1176)}  # exactly 0.98 of 1200
    db.add(TrackWaveformRecording(event_id=event.id, spotify_track_id="trk-long",
                                  seconds=json.dumps({str(k): v for k, v in seed2.items()}),
                                  duration_ms=120000, status="partial", block_ms=100,
                                  recording_plays=3, revalidation_pending=0, created_at=now, updated_at=now))
    db.commit()
    row = wr.get_recording(db, event.id, "trk-long")
    assert wr.coverage_of(row) == 0.98
    assert wr.recording_mode(row) == "partial_refetch"  # exactly 0.98 >= gate 0.98
    wr.discard_blocks(db, event.id, "trk-long", [0])  # 1175/1200 = 0.979 < 0.98
    row = wr.get_recording(db, event.id, "trk-long")
    assert wr.recording_mode(row) == "full_revalidation"


# --- D-560 (R1): pending=0 clear gate after full_revalidation ---


def _r1_row(db, event, blocks=96, duration=10000, track_id="trk-rec"):
    now = to_iso(datetime.now(timezone.utc))
    row = TrackWaveformRecording(
        event_id=event.id, spotify_track_id=track_id,
        seconds=json.dumps({str(i): [0.5, 0.5] for i in range(blocks)}),
        duration_ms=duration, status="partial", block_ms=100,
        recording_plays=1, revalidation_pending=1, created_at=now, updated_at=now,
    )
    db.add(row)
    db.commit()
    return row


def test_d560_clear_all_conditions_pending_zero(db, event, song):
    """D-560: unchanged tonality + BPM diff 2 (< 3) + coverage 0.96 >= gate 0.95 ->
    revalidation_pending = 0 even though 4 raster indices are still missing."""
    _r1_row(db, event, blocks=96)  # coverage 0.96 of 100, gate 0.95
    baseline = {"track_key": 4, "track_mode": 1, "bpm": 120.0}
    final = {"track_key": 4, "track_mode": 1, "bpm": 122.0}
    pending = wr.apply_revalidation(
        db, event.id, "trk-rec", [[i, [0.5, 0.5]] for i in range(96)],
        final_analysis=final, baseline=baseline,
    )
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert pending is False
    assert row.revalidation_pending == 0  # cleared despite the incomplete raster


def test_d560_bpm_diff_exactly_3_blocks_clear(db, event, song):
    """D-560: |final - baseline| == 3 is NOT < 3 -> no clear -> raster rule decides
    (4 raster indices missing -> pending = 1). A failed BPM condition never sets
    pending itself, it only blocks the clear."""
    _r1_row(db, event, blocks=96)
    baseline = {"track_key": 4, "track_mode": 1, "bpm": 120.0}
    final = {"track_key": 4, "track_mode": 1, "bpm": 123.0}  # diff exactly 3
    pending = wr.apply_revalidation(
        db, event.id, "trk-rec", [[i, [0.5, 0.5]] for i in range(96)],
        final_analysis=final, baseline=baseline,
    )
    db.commit()
    assert pending is True  # raster rule: 96 of 100 -> still missing
    assert wr.get_recording(db, event.id, "trk-rec").revalidation_pending == 1
    # diff 2.99 -> clear
    _r1_row(db, event, blocks=96, track_id="trk-rec-b")
    pending = wr.apply_revalidation(
        db, event.id, "trk-rec-b", [[i, [0.5, 0.5]] for i in range(96)],
        final_analysis={"track_key": 4, "track_mode": 1, "bpm": 122.99}, baseline=baseline,
    )
    db.commit()
    assert pending is False
    assert wr.get_recording(db, event.id, "trk-rec-b").revalidation_pending == 0


def test_d560_bpm_missing_never_sets_pending_but_blocks_clear(db, event, song):
    """D-560: baseline_bpm or final_bpm missing -> BPM condition unmet -> no clear ->
    raster rule only. With a complete raster the raster rule yields pending = 0."""
    _r1_row(db, event, blocks=100)  # full raster
    baseline = {"track_key": 4, "track_mode": 1, "bpm": None}
    pending = wr.apply_revalidation(
        db, event.id, "trk-rec", [[i, [0.5, 0.5]] for i in range(100)],
        final_analysis={"track_key": 4, "track_mode": 1, "bpm": 200.0}, baseline=baseline,
    )
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert pending is False and row.revalidation_pending == 0  # raster complete -> raster rule says 0
    # ...but with an incomplete raster the same missing BPM yields pending = 1 (raster rule)
    _r1_row(db, event, blocks=96, track_id="trk-rec-b")
    pending = wr.apply_revalidation(
        db, event.id, "trk-rec-b", [[i, [0.5, 0.5]] for i in range(96)],
        final_analysis={"track_key": 4, "track_mode": 1, "bpm": 200.0}, baseline=baseline,
    )
    db.commit()
    assert pending is True
    assert wr.get_recording(db, event.id, "trk-rec-b").revalidation_pending == 1


def test_d560_tonality_change_blocks_clear(db, event, song):
    """D-560: a tonality change vs the baseline fails clear condition (a) -> raster rule."""
    _r1_row(db, event, blocks=96)
    baseline = {"track_key": 4, "track_mode": 1, "bpm": 120.0}
    final = {"track_key": 9, "track_mode": 0, "bpm": 121.0}  # tonality changed
    pending = wr.apply_revalidation(
        db, event.id, "trk-rec", [[i, [0.5, 0.5]] for i in range(96)],
        final_analysis=final, baseline=baseline,
    )
    db.commit()
    assert pending is True  # raster rule (96 of 100 missing 4)
    assert wr.get_recording(db, event.id, "trk-rec").revalidation_pending == 1


def test_d560_coverage_exactly_at_gate_clears(db, event, song):
    """D-560: coverage exactly 0.95 (gate of a 10 s song) -> clear; 0.94 -> no clear."""
    _r1_row(db, event, blocks=95)  # exactly 0.95
    baseline = {"track_key": 4, "track_mode": 1, "bpm": 120.0}
    final = {"track_key": 4, "track_mode": 1, "bpm": 120.0}  # identical BPM
    pending = wr.apply_revalidation(
        db, event.id, "trk-rec", [[i, [0.5, 0.5]] for i in range(95)],
        final_analysis=final, baseline=baseline,
    )
    db.commit()
    assert pending is False
    assert wr.get_recording(db, event.id, "trk-rec").revalidation_pending == 0
    # 0.94 -> below gate -> raster rule -> pending
    _r1_row(db, event, blocks=94, track_id="trk-rec-b")
    pending = wr.apply_revalidation(
        db, event.id, "trk-rec-b", [[i, [0.5, 0.5]] for i in range(94)],
        final_analysis=final, baseline=baseline,
    )
    db.commit()
    assert pending is True
    assert wr.get_recording(db, event.id, "trk-rec-b").revalidation_pending == 1


def test_d560_without_final_analysis_raster_rule_unchanged(db, event, song):
    """D-560: no final_analysis/baseline (direct call) -> the clear condition cannot be
    evaluated -> the D-548 raster rule alone decides (regression guard)."""
    _r1_row(db, event, blocks=96)
    pending = wr.apply_revalidation(db, event.id, "trk-rec", [[i, [0.5, 0.5]] for i in range(96)])
    db.commit()
    assert pending is True
    assert wr.get_recording(db, event.id, "trk-rec").revalidation_pending == 1


# --- D-561 (R2): partial_refetch until 100% over the full heartbeat lifecycle ---


def test_d561_partial_refetch_until_complete_lifecycle(db, event, song, device, monkeypatch):
    """D-561/D-560: after a D-560-cleared full_revalidation (pending = 0 at 96% coverage)
    recording_mode serves partial_refetch on EVERY further play (plays==2 branch, then
    the plays>=3 gap-refetch branch) until coverage reaches 1.0 -> complete -> mode None."""
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    other = Song(event_id=event.id, spotify_track_id="trk-other", title="Anderer", artist="Andere",
                 duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=2)
    db.add(other)
    db.commit()
    # play 1 (initial): 96 of 100 blocks -> partial, plays = 1
    device_routes.heartbeat(_play_beat(pos=0, samples=VARYING(96, base=0.3)), db=db, x_device_token="tok")
    device_routes.heartbeat(_play_beat(pos=10000, playing=False), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.status == "partial" and row.recording_plays == 1
    # the daemon reported the analysis during play 1 (stored via initial mode)
    wr.set_analysis(db, event.id, "trk-rec", key=4, mode=1, bpm=120.0)
    db.commit()
    # play 2 (full_revalidation): same blocks redelivered; the change beat carries the
    # final_analysis with unchanged tonality and BPM +1 -> D-560 clear -> pending = 0
    res = device_routes.heartbeat(_play_beat(pos=0), db=db, x_device_token="tok")
    assert res["waveform_record_requested"]["mode"] == "full_revalidation"
    device_routes.heartbeat(_play_beat(pos=5000, samples=VARYING(96, base=0.3)), db=db, x_device_token="tok")
    beat = _beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    beat["final_analysis"] = {"track_key": 4, "track_mode": 1, "bpm": 121.0}
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.recording_plays == 2
    assert row.revalidation_pending == 0  # D-560 clear (coverage 0.96 >= 0.95, bpm diff 1)
    assert wr.recording_mode(row) == "partial_refetch"  # plays == 2 branch
    # play 3 (partial_refetch, plays==2 branch): deliver blocks 96, 97 -> coverage 0.98
    res = device_routes.heartbeat(_play_beat(pos=0, samples=VARYING(100, base=0.3)[96:98]), db=db, x_device_token="tok")
    req = res["waveform_record_requested"]
    assert req["mode"] == "partial_refetch"
    # the beat's own samples (96, 97) are already merged -> the window still misses 98, 99 (+100)
    assert 96 not in req["missing_blocks"] and 98 in req["missing_blocks"] and 99 in req["missing_blocks"]
    device_routes.heartbeat(_play_beat(pos=10000, playing=False), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.recording_plays == 3
    assert wr.coverage_of(row) == 0.98
    assert wr.recording_mode(row) == "partial_refetch"  # plays >= 3 branch, 0.98 >= gate 0.95
    # play 4: request still partial_refetch (plays>=3 branch, 0.98 >= gate) ...
    res = device_routes.heartbeat(_play_beat(pos=0), db=db, x_device_token="tok")
    assert res["waveform_record_requested"]["mode"] == "partial_refetch"
    assert 98 in res["waveform_record_requested"]["missing_blocks"]
    # ... then deliver the last two blocks -> coverage 1.0 -> complete -> mode None
    device_routes.heartbeat(_play_beat(pos=5000, samples=VARYING(100, base=0.3)[98:100]), db=db, x_device_token="tok")
    device_routes.heartbeat(_play_beat(pos=10000, playing=False), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr.coverage_of(row) == 1.0
    assert row.status == "complete"
    assert wr.recording_mode(row) is None
    assert wr.needs_recording(db, event.id, "trk-rec") is False
    res = device_routes.heartbeat(_play_beat(pos=0), db=db, x_device_token="tok")
    assert "waveform_record_requested" not in res
    device_routes._wf_sessions.clear()


# --- D-563 (R4): noise gate at full_revalidation ---


def _r4_row(db, event, blocks=100, duration=10000, noise_count=0):
    now = to_iso(datetime.now(timezone.utc))
    row = TrackWaveformRecording(
        event_id=event.id, spotify_track_id="trk-rec",
        seconds=json.dumps({str(i): [0.5, 0.5] for i in range(blocks)}),
        duration_ms=duration, status="partial", block_ms=100,
        recording_plays=1, revalidation_pending=0, noise_pending_count=noise_count,
        created_at=now, updated_at=now,
    )
    db.add(row)
    db.commit()
    return row


def test_d563_noise_run_of_3_discards_but_stays_above_gate(db, event, song):
    """D-563: 3 consecutive blocks deviating > 0.25 -> gate triggers; the affected blocks
    are discarded (stored + history) and NOT merged; coverage 0.97 >= gate 0.95 -> pending 0,
    noise_pending_count unchanged."""
    row = _r4_row(db, event)
    row.analysis_history = json.dumps({"blocks": {"10": [[0.5, 0.5], [0.5, 0.5]]}, "bpm": []})
    db.commit()
    samples = [[i, [0.5, 0.5]] for i in range(100)]
    for i in (10, 11, 12):
        samples[i] = [i, [1.0, 1.0]]  # deviation 0.5 > 0.25, run of exactly 3
    pending = wr.apply_revalidation(db, event.id, "trk-rec", samples)
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert pending is False
    assert row.revalidation_pending == 0
    assert row.noise_pending_count == 0  # only incremented when pending is set
    blocks = wr._load_blocks(row)
    assert 10 not in blocks and 11 not in blocks and 12 not in blocks  # discarded
    assert blocks[0] == [0.5, 0.5] and blocks[13] == [0.5, 0.5]  # others merged/stored
    assert "10" not in wr._load_history(row)["blocks"]  # history entry dropped too
    assert wr.coverage_of(row) == 0.97


def test_d563_two_consecutive_deviations_do_not_trigger(db, event, song):
    """D-563: a run of exactly 2 affected blocks (< NOISE_TRIGGER_CONSECUTIVE_BLOCKS)
    does NOT trigger the gate - the values merge via the history as usual."""
    _r4_row(db, event)
    samples = [[i, [0.5, 0.5]] for i in range(100)]
    for i in (10, 11):
        samples[i] = [i, [1.0, 1.0]]  # run of 2 -> no trigger
    pending = wr.apply_revalidation(db, event.id, "trk-rec", samples)
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert pending is False  # raster complete -> raster rule
    assert row.noise_pending_count == 0
    assert wr._load_blocks(row)[10] == [0.75, 0.75]  # merged mean, not discarded
    assert "10" not in wr._load_history(row)["blocks"]  # history dropped at coverage 1.0 (D-535)


def test_d563_below_gate_sets_pending_and_counts(db, event, song):
    """D-563: the discard drops coverage below the gate (94/100 = 0.94 < 0.95) ->
    pending = 1 and noise_pending_count += 1 (1 -> here 0 -> 1)."""
    _r4_row(db, event)
    samples = [[i, [0.5, 0.5]] for i in range(100)]
    for i in range(10, 16):  # 6 consecutive deviating blocks -> discard 6 -> coverage 0.94
        samples[i] = [i, [1.0, 1.0]]
    pending = wr.apply_revalidation(db, event.id, "trk-rec", samples)
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert pending is True
    assert row.revalidation_pending == 1
    assert row.noise_pending_count == 1
    assert wr.coverage_of(row) == 0.94
    assert all(i not in wr._load_blocks(row) for i in range(10, 16))


def test_d563_cap_reached_merges_normally_and_never_pending_again(db, event, song):
    """D-563: noise_pending_count 1 -> 2 on a second below-gate discard; at the cap (2)
    the gate stops discarding and never sets pending again - values merge via history."""
    _r4_row(db, event, noise_count=1)
    samples = [[i, [0.5, 0.5]] for i in range(100)]
    for i in range(10, 16):
        samples[i] = [i, [1.0, 1.0]]
    pending = wr.apply_revalidation(db, event.id, "trk-rec", samples)
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert pending is True and row.noise_pending_count == 2  # 1 -> 2, still below cap behavior
    # now at the cap: same noisy play again -> merge normally, no discard, no pending
    pending = wr.apply_revalidation(db, event.id, "trk-rec", samples)
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert pending is False  # cap reached -> the gate never sets pending again
    assert row.noise_pending_count == 2  # unchanged
    blocks = wr._load_blocks(row)
    assert all(i in blocks for i in range(10, 16))  # nothing discarded at the cap
    assert blocks[10] == [1.0, 1.0]  # re-stored as fresh first measurements, not merged
    assert wr.coverage_of(row) == 1.0  # the refilled raster is complete again
    assert row.revalidation_pending == 0


def test_d563_noise_gate_only_discards_affected_blocks(db, event, song):
    """D-563: only the affected run is discarded; deviating single blocks outside the
    run (isolated, no run of 3) merge normally via the history."""
    _r4_row(db, event)
    samples = [[i, [0.5, 0.5]] for i in range(100)]
    samples[0] = [0, [0.7, 0.7]]   # isolated deviation 0.2 (< 0.25 -> not affected)
    samples[50] = [50, [0.3, 0.3]]  # isolated deviation 0.2 (< 0.25 -> not affected)
    for i in (20, 21, 22, 23):
        samples[i] = [i, [1.0, 1.0]]  # run of 4 -> trigger; affected = exactly these 4
    pending = wr.apply_revalidation(db, event.id, "trk-rec", samples)
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert pending is False  # coverage 0.96 >= 0.95
    blocks = wr._load_blocks(row)
    assert all(i not in blocks for i in (20, 21, 22, 23))  # the run is discarded
    assert blocks[0] == [0.6, 0.6]   # non-affected deviation merged (mean of 0.5 and 0.7)
    assert blocks[50] == [0.4, 0.4]  # non-affected deviation merged (mean of 0.5 and 0.3)


def test_d563_reset_recording_clears_noise_pending_count(db, event, song):
    """D-563: reset_recording_for_rerecord resets noise_pending_count like recording_plays."""
    row = _r4_row(db, event, noise_count=2)
    row.status = "invalidated"
    db.commit()
    assert wr.reset_recording_for_rerecord(db, event.id, "trk-rec") is True
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.noise_pending_count == 0
    assert row.recording_plays == 0 and row.revalidation_pending == 0


# --- D-567: heartbeat waveform merges run parallel to a playlist sync, no lock errors ---


async def test_d567_heartbeat_waveform_merge_parallel_to_sync(file_db, monkeypatch):
    """D-567: heartbeats carrying waveform_samples run while a playlist sync is parked
    between page fetches - no 'database is locked', the heartbeat answers fast with the
    waveform_ack, the merges land in the recording row, and the SSE blocks delta is
    published (parallel to the sync, after the commit)."""
    import threading
    import time

    from sqlalchemy import select

    from app.models import Event, PlaybackDevice, Song
    from app.services import live as live_hub
    from app.services.playback import hash_token
    from app.services.playlist import sync_playlist_from_spotify
    from tests.conftest import GatedPagesClient

    _daemon_mode(monkeypatch)
    session, session_factory, event = file_db
    seed = session_factory()
    seed.add(PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), restart_on_exit=1, created_at=to_iso(datetime.now(timezone.utc))))
    seed.add(Song(event_id=event.id, spotify_track_id="trk-rec", title="Testlied", artist="Künstler",
                  duration_ms=200000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=1))
    seed.commit()
    seed.close()

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(live_hub, "publish", lambda kind, payload: published.append((kind, payload)))

    errors: list[str] = []
    hb_secs: list[float] = []
    acks: list = []

    def run_heartbeat(samples):
        s2 = session_factory()
        try:
            payload = {
                "spotify_process_status": "running",
                "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 3000},
                "audio_devices": [{"id": "d1", "name": "Spk", "is_default": True}],
                "waveform_samples": samples,
            }
            t0 = time.monotonic()
            res = device_routes.heartbeat(payload, db=s2, x_device_token="tok")
            hb_secs.append(time.monotonic() - t0)
            acks.append(res.get("waveform_ack"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"heartbeat: {exc!r}")
        finally:
            s2.close()

    def _item(tid):
        return {"item": {"id": tid, "type": "track", "name": f"Song {tid}", "artists": [{"name": "K"}],
                         "duration_ms": 1000, "album": {"images": []}}}

    items = [_item("trk-rec")] + [_item(f"{i:022d}") for i in range(250)]
    client = GatedPagesClient(items, gate_after_call=2)
    sync_task = asyncio.create_task(sync_playlist_from_spotify(session, client, event, "admin-token"))
    # bounded wait until the sync is parked between pages (no fixed sleep)
    for _ in range(200):
        if client.calls >= 2:
            break
        await asyncio.sleep(0.01)
    assert client.calls == 2  # sync parked between pages

    threads = [
        threading.Thread(target=run_heartbeat, args=([[0, [0.5, 0.5]], [1, [0.6, 0.6]]],)),
        threading.Thread(target=run_heartbeat, args=([[2, [0.7, 0.7]], [3, [0.8, 0.8]]],)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    client.gate.set()
    result = await sync_task

    assert result["synced"] is True
    assert not errors, errors
    assert not any("database is locked" in e for e in errors)
    assert hb_secs and max(hb_secs) < 5.0, f"heartbeat must answer fast: {hb_secs}"
    assert all(a is not None and a >= 0 for a in acks), f"waveform_ack missing: {acks}"
    # the merges landed despite the parallel sync
    row = session.execute(
        select(TrackWaveformRecording).where(TrackWaveformRecording.event_id == event.id, TrackWaveformRecording.spotify_track_id == "trk-rec")
    ).scalar_one_or_none()
    assert row is not None
    blocks = wr._load_blocks(row)
    assert set(blocks) >= {0, 1, 2, 3}, f"merged blocks missing: {sorted(blocks)}"
    # the SSE blocks delta was published (parallel to the sync, after the commit)
    block_events = [p for k, p in published if k == "blocks"]
    assert block_events, "SSE blocks delta must be published"
    assert any(ev.get("blocks_collected") == 4 for ev in block_events), block_events



# --- D-570: per-block feature flags - persistence, majority merge, altrow marker ---


def _fblocks(levels, start=0):
    return [[i, [lv, lv]] for i, lv in enumerate(levels, start=start)]


def _beat_flags(playback, samples=None, flags=None):
    payload = _beat(playback, samples=samples)
    if flags is not None:
        payload["feature_flags"] = flags
    return payload


def test_d570_merge_feature_flags_first_write_wins_and_marker(db, event, song, monkeypatch):
    """D-570: live merge - first write wins per block, the altrow marker flips from NULL
    (no flag data) to a JSON object on the first flag batch; a re-delivered batch does not
    overwrite."""
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, _fblocks([0.5] * 20))
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.feature_flags is None  # altrow marker before any flag batch
    ack = wr.merge_feature_flags(db, event.id, "trk-rec", [[3, ["zaag"]], [5, ["metal_wall", "zaag"]]])
    db.commit()
    assert ack == 5
    flags = wr._load_flags(wr.get_recording(db, event.id, "trk-rec"))
    assert flags == {3: ["zaag"], 5: ["metal_wall", "zaag"]}
    # re-delivery (lost ack) must not overwrite
    wr.merge_feature_flags(db, event.id, "trk-rec", [[3, ["triplet_kick"]], [7, ["reverse_bass"]]])
    db.commit()
    flags = wr._load_flags(wr.get_recording(db, event.id, "trk-rec"))
    assert flags[3] == ["zaag"] and flags[7] == ["reverse_bass"]
    # unknown flag names are dropped
    wr.merge_feature_flags(db, event.id, "trk-rec", [[9, ["zaag", "genre_metal"]]])
    db.commit()
    assert wr._load_flags(wr.get_recording(db, event.id, "trk-rec"))[9] == ["zaag"]


def test_d570_majority_flags_strict_majority():
    """D-570: a flag counts when set in MORE than half of all measurements (per flag
    independent); exactly 50 percent is NO majority; a single measurement yields its flags."""
    assert wr.majority_flags([["zaag"]]) == ["zaag"]
    assert wr.majority_flags([["zaag"], []]) == []  # 1/2 is not > 1/2
    assert wr.majority_flags([["zaag"], ["zaag"], []]) == ["zaag"]  # 2/3 > 1/2
    # PLG-ANF-013: union of the voted flags, sorted - plugin flags like "microwave" count too
    assert wr.majority_flags([["zaag"], ["triplet_kick"], ["zaag", "triplet_kick"]]) == ["triplet_kick", "zaag"]  # 2/3 each
    assert wr.majority_flags([["zaag"], ["triplet_kick"]]) == []  # 1/2 each
    assert wr.majority_flags([]) == []
    assert wr.majority_flags([["microwave"], ["microwave"], []]) == ["microwave"]
    assert wr.majority_flags([["microwave"], ["zaag"]]) == []


def test_d570_revalidation_merges_flags_with_majority(db, event, song, monkeypatch):
    """D-570: a full_revalidation play appends flag measurements to the per-block history
    (parallel to the block values, seeded with the stored flags); the stored flag set takes
    the strict-majority merged result."""
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, _fblocks([0.5] * 20))
    wr.merge_feature_flags(db, event.id, "trk-rec", [[i, ["zaag"]] for i in range(10)] + [[i, []] for i in range(10, 20)])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    row.revalidation_pending = 1
    db.commit()
    # revalidation play: blocks 0..9 now measured WITHOUT zaag (stored [zaag] + new [] -> 1/2 -> no
    # majority); blocks 10..19 measured WITH zaag (stored [] + new [zaag] -> 1/2 -> no majority);
    # block 5 measured zaag again -> [zaag], [], [zaag] -> 2/3 -> zaag
    wr.apply_revalidation(
        db, event.id, "trk-rec", _fblocks([0.5] * 20),
        feature_flags=[[i, []] for i in range(10)] + [[i, ["zaag"]] for i in range(10, 20)] + [[5, ["zaag"]]],
    )
    db.commit()
    flags = wr._load_flags(wr.get_recording(db, event.id, "trk-rec"))
    assert flags[0] == []  # stored [zaag] + new [] -> 1/2 -> no majority
    assert flags[5] == ["zaag"]  # [zaag], [], [zaag] -> 2/3 -> zaag
    assert flags[10] == []  # stored [] + new [zaag] -> 1/2 -> no majority
    hist = wr._load_history(wr.get_recording(db, event.id, "trk-rec"))
    assert len(hist["flags"]["5"]) == 3  # seeded with stored + 2 measurements


def test_d570_discard_blocks_removes_flags_and_history(db, event, song):
    """D-570: discard_blocks removes the stored flags AND the flag history of the
    discarded indices (D-563 noise gate)."""
    wr.merge_samples(db, event.id, "trk-rec", 10000, _fblocks([0.5] * 10))
    wr.merge_feature_flags(db, event.id, "trk-rec", [[i, ["zaag"]] for i in range(10)])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    row.revalidation_pending = 1
    db.commit()
    wr.apply_revalidation(db, event.id, "trk-rec", _fblocks([0.5] * 10), feature_flags=[[i, ["zaag"]] for i in range(10)])
    db.commit()
    assert wr.discard_blocks(db, event.id, "trk-rec", [2, 3, 4]) == 3
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    flags = wr._load_flags(row)
    assert 2 not in flags and 3 not in flags and 4 not in flags and flags[5] == ["zaag"]
    hist = wr._load_history(row)
    assert "2" not in hist["flags"] and "5" in hist["flags"]


def test_d570_reset_rerecord_clears_flags_to_marker(db, event, song):
    """D-570: reset_recording_for_rerecord clears the flags of the old wave back to the
    NULL marker (no flag data); the next flag batch flips it again."""
    wr.merge_samples(db, event.id, "trk-rec", 10000, _fblocks([0.5] * 10))
    wr.merge_feature_flags(db, event.id, "trk-rec", [[0, ["zaag"]]])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    row.status = "invalidated"
    db.commit()
    assert wr.reset_recording_for_rerecord(db, event.id, "trk-rec") is True
    db.commit()
    assert wr.get_recording(db, event.id, "trk-rec").feature_flags is None
    wr.merge_feature_flags(db, event.id, "trk-rec", [[0, ["metal_wall"]]])
    db.commit()
    assert wr._load_flags(wr.get_recording(db, event.id, "trk-rec")) == {0: ["metal_wall"]}


def test_d570_recordings_flags_and_live_waveform(db, event, song, monkeypatch):
    """D-570: recordings_flags serves {str(idx): [flags]} per finished row, None for a row
    without flag data (altrow exemption); live_waveform carries the flags key."""
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, _fblocks([0.5] * 10))
    wr.merge_feature_flags(db, event.id, "trk-rec", [[2, ["zaag"]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    wr.merge_samples(db, event.id, "trk-old", 10000, _fblocks([0.4] * 10))
    wr.finalize_recording(db, event.id, "trk-old", 10000)
    db.commit()
    flags = wr.recordings_flags(db, event.id, ["trk-rec", "trk-old"])
    assert flags["trk-rec"] == {"2": ["zaag"]}
    assert flags["trk-old"] is None  # altrow: no flag data
    live = wr.live_waveform(db, event.id, "trk-rec")
    assert live["flags"] == {"2": ["zaag"]}
    assert wr.live_waveform(db, event.id, "trk-old")["flags"] is None
    assert wr.live_waveform(db, event.id, "nope")["flags"] is None


def test_d570_heartbeat_carries_feature_flags_into_row_and_sse_delta(db, event, song, device, monkeypatch):
    """D-570: a heartbeat with feature_flags stores them on the row (first write wins) and
    publishes them in the SSE blocks delta; a heartbeat WITHOUT the field (old daemon)
    leaves a fresh row's marker at NULL."""
    _daemon_mode(monkeypatch)
    from app.services import live as live_hub
    from app.routes import device as device_routes

    published = []
    monkeypatch.setattr(live_hub, "publish", lambda kind, payload: published.append((kind, payload)))
    device_routes.heartbeat(_beat_flags(PLAYING, samples=[[0, [0.5, 0.5]]], flags=[[0, ["zaag"]], [1, ["triplet_kick"]]]), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert wr._load_flags(row) == {0: ["zaag"], 1: ["triplet_kick"]}
    deltas = [p for k, p in published if k == "blocks"]
    assert deltas and deltas[0].get("feature_flags") == [[0, ["zaag"]], [1, ["triplet_kick"]]]
    # old daemon: no feature_flags field -> the fresh row of the other song keeps NULL
    other = Song(event_id=event.id, spotify_track_id="trk-old", title="Anderer", artist="Andere",
                 duration_ms=10000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2)
    db.add(other)
    db.commit()
    published.clear()
    device_routes.heartbeat(_beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100}, samples=[[0, [0.4, 0.4]]]), db=db, x_device_token="tok")
    db.commit()
    assert wr.get_recording(db, event.id, "trk-old").feature_flags is None
    deltas = [p for k, p in published if k == "blocks"]
    assert all("feature_flags" not in d for d in deltas)


def test_d597_play_session_keeps_all_flag_measurements_and_play_end_majority(db, event, song, device, monkeypatch):
    """D-597: the per-play session keeps EVERY delivered (idx, [flags]) measurement (list,
    no dedup) - the daemon aggregates each block over all covering windows and may
    re-deliver refined values; the revalidation play-end merge then computes the strict
    per-block majority over all measurements of the play (persistence D-570 unchanged:
    live merge stays first-write-wins)."""
    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    # stored partial row (blocks 0..49 of 100) with block 0 flag zaag, full_revalidation play
    wr.merge_samples(db, event.id, "trk-rec", 10000, VARYING(50, base=0.3))
    wr.merge_feature_flags(db, event.id, "trk-rec", [[0, ["zaag"]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    row = wr.get_recording(db, event.id, "trk-rec")
    row.recording_plays = 1  # -> next play is full_revalidation (D-497)
    db.commit()
    # play start (song change beat) opens the session
    device_routes.heartbeat(_play_beat(pos=0), db=db, x_device_token="tok")
    db.commit()
    sess = device_routes._wf_sessions.get((event.id, "trk-rec"))
    assert sess is not None and sess["mode"] == "full_revalidation"
    # the play delivers block 0's flags three times with changing content (window refinements)
    device_routes.heartbeat(_beat_flags({**PLAYING, "position_ms": 100}, samples=[[0, [0.6, 0.6]]], flags=[[0, ["zaag"]]]), db=db, x_device_token="tok")
    device_routes.heartbeat(_beat_flags({**PLAYING, "position_ms": 200}, samples=[[1, [0.6, 0.6]]], flags=[[0, ["zaag", "metal_wall"]]]), db=db, x_device_token="tok")
    device_routes.heartbeat(_beat_flags({**PLAYING, "position_ms": 300}, samples=[[2, [0.6, 0.6]]], flags=[[0, []]]), db=db, x_device_token="tok")
    db.commit()
    assert sess["flags"] == [[0, ["zaag"]], [0, ["metal_wall", "zaag"]], [0, []]]  # all kept (D-597)
    # live row merge stays first-write-wins (D-570 unchanged)
    assert wr._load_flags(wr.get_recording(db, event.id, "trk-rec"))[0] == ["zaag"]
    # play end -> apply_revalidation merges all 3 measurements + stored seed via history:
    # zaag 2/4 > half, metal_wall 1/4 not -> stored flags become zaag only
    device_routes.heartbeat(_play_beat(pos=10000, playing=False), db=db, x_device_token="tok")
    db.commit()
    assert wr._load_flags(wr.get_recording(db, event.id, "trk-rec"))[0] == ["zaag"]
    device_routes._wf_sessions.clear()


def test_d599_heartbeat_publishes_waveform_events_and_snapshot_carries_them(db, event, song, device, monkeypatch):
    """D-599: the daemon's waveform_events (position/track_change/pause/play/shuffle/loop)
    are popped from the heartbeat payload (never land in last_report_json), published as
    their own SSE event and carried in the SSE snapshot; old daemons without the field are
    unaffected (downward compatible)."""
    _daemon_mode(monkeypatch)
    from app.services import live as live_hub
    from app.routes import device as device_routes

    published = []
    monkeypatch.setattr(live_hub, "publish", lambda kind, payload: published.append((kind, payload)))
    device_routes._last_waveform_events.clear()
    events = [
        {"type": "position", "position_ms": 3000, "observed_ts": 1.5},
        {"type": "shuffle", "enabled": True},
    ]
    beat = _beat(PLAYING)
    beat["waveform_events"] = events
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    ev_pub = [p for k, p in published if k == "waveform_events"]
    assert ev_pub and ev_pub[0]["events"] == events  # pushed as SSE event
    # popped -> never persisted into last_report_json
    import json as _json
    assert "waveform_events" not in _json.loads(device.last_report_json)
    # snapshot carries the latest events
    import asyncio as _asyncio
    snap = _asyncio.run(public_routes.public_status_stream_snapshot(db)) if hasattr(public_routes, "public_status_stream_snapshot") else None
    from app.routes.public import _live_snapshot
    snap = _live_snapshot(db)
    assert [e["type"] for e in snap["waveform_events"]] == ["position", "shuffle"]
    assert all("received_at" in e for e in snap["waveform_events"])
    # old daemon: no waveform_events field -> no publish, snapshot list unchanged/empty
    published.clear()
    device_routes._last_waveform_events.clear()
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 4000}), db=db, x_device_token="tok")
    db.commit()
    assert not [p for k, p in published if k == "waveform_events"]
    assert _live_snapshot(db)["waveform_events"] == []
    device_routes._last_waveform_events.clear()


def test_d570_waveforms_endpoint_serves_flags_map(db, event, song, monkeypatch):
    """D-570: /api/public/waveforms carries the flags map in daemon mode (None per track
    without flag data), empty in api mode."""
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-rec", 10000, _fblocks([0.5] * 10))
    wr.merge_feature_flags(db, event.id, "trk-rec", [[4, ["reverse_bass"]]])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    db.commit()
    out = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert out["flags"]["trk-rec"] == {"4": ["reverse_bass"]}
    _api_mode(monkeypatch)
    out = public_routes.public_waveforms(ids="trk-rec", db=db)
    assert out["flags"] == {}


# --- D-612 (P6): WAVEFORM_ACK_MODE lazy (default) | dominant | replay ---


def test_d612_lazy_default_acks_committed_batch_in_same_beat(db, event, song, device, monkeypatch):
    # R3: lazy (default) acks a batch in the SAME beat once its merge committed - no
    # follow-up beat needed (previously the last blocks of a play hung unacked at song
    # end); the watermark still never skips a failed earlier batch
    _daemon_mode_ack(monkeypatch, "lazy")
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()
    res1 = device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]], [1, [0.6, 0.6]]]), db=db, x_device_token="tok")
    db.commit()
    assert res1["waveform_ack"] == 1  # R3: committed in this beat -> acked immediately
    res2 = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 5000}, samples=[[2, [0.7, 0.7]]]), db=db, x_device_token="tok")
    db.commit()
    assert res2["waveform_ack"] == 2  # monotonic watermark over both committed batches
    res3 = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 6000}), db=db, x_device_token="tok")
    assert res3["waveform_ack"] == 2  # no new batch -> previous ack stands
    assert "waveform_replay" not in res3
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()


def test_r3_lazy_acks_last_play_beat_without_followup_and_finalizes_partial(db, event, song, device, monkeypatch):
    # R3: the LAST beat of a play carries samples and no follow-up beat comes while
    # playing - lazy mode must ack that batch in the same response (no hang), and the
    # stop beat finalizes the row partial; the next play's record request then carries
    # the missing raster indices (partial_refetch gap refetch until complete)
    _daemon_mode_ack(monkeypatch, "lazy")
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()
    duration = song.duration_ms  # 10000 ms -> 100 blocks
    samples = [[i, [0.3 + (i % 10) * 0.05, 0.3 + (i % 10) * 0.05]] for i in range(50)]  # only the first half recorded (real dynamic range, not noise)
    res1 = device_routes.heartbeat(_beat(PLAYING, samples=samples), db=db, x_device_token="tok")
    db.commit()
    assert res1["waveform_ack"] == 49  # R3: acked in the same beat, no follow-up needed
    # song ends: next beat reports not playing -> finalize partial
    res2 = device_routes.heartbeat(_beat({**PLAYING, "playing": False, "position_ms": 10000}), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, song.spotify_track_id)
    assert row.status == "partial"
    assert wr.recording_mode(row) in ("full_revalidation", "partial_refetch")  # gaps refetched on a later play
    assert wr.missing_blocks(db, event.id, song.spotify_track_id) == list(range(50, 100))
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()


def test_d612_dominant_acks_immediately(db, event, song, device, monkeypatch):
    # dominant = legacy D-567 behavior: ack = max parsed index of THIS batch, immediately
    _daemon_mode_ack(monkeypatch, "dominant")
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()
    res = device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]], [3, [0.6, 0.6]]]), db=db, x_device_token="tok")
    assert res["waveform_ack"] == 3
    assert device_routes._wf_ack_pending == {}  # dominant parks no pending slot
    device_routes._wf_sessions.clear()


def test_d612_replay_mode_merge_failure_sends_no_ack_and_replay_marker(db, event, song, device, monkeypatch):
    # replay: like lazy, PLUS on merge failure no ack and an explicit waveform_replay
    # marker in the next response (old daemons ignore the unknown field)
    _daemon_mode_ack(monkeypatch, "replay")
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()
    orig_merge = wr.merge_samples

    def boom(*a, **k):
        raise RuntimeError("simulated merge failure")

    monkeypatch.setattr(wr, "merge_samples", boom)
    with pytest.raises(RuntimeError):
        device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]]]), db=db, x_device_token="tok")
    slot = device_routes._wf_ack_pending[device.id]
    assert slot == {"ack": 0, "ok": False}  # merge failed -> not acked
    monkeypatch.setattr(wr, "merge_samples", orig_merge)
    # next beat: previous batch failed -> replay marker, still no ack for it
    res2 = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 5000}, samples=[[1, [0.6, 0.6]]]), db=db, x_device_token="tok")
    db.commit()
    assert res2.get("waveform_replay") is True
    assert "waveform_ack" not in res2  # the failed batch is never acked
    # the working second batch parks a fresh slot; beat 3 acks it (no replay marker then)
    res3 = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 6000}), db=db, x_device_token="tok")
    assert res3["waveform_ack"] == 1
    assert "waveform_replay" not in res3
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()


def test_d612_lazy_mode_merge_failure_no_ack_no_marker(db, event, song, device, monkeypatch):
    # lazy: merge failure -> no ack on the next beat and NO replay marker (unlike replay)
    _daemon_mode_ack(monkeypatch, "lazy")
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()
    orig_merge = wr.merge_samples

    def boom(*a, **k):
        raise RuntimeError("simulated merge failure")

    monkeypatch.setattr(wr, "merge_samples", boom)
    with pytest.raises(RuntimeError):
        device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]]]), db=db, x_device_token="tok")
    monkeypatch.setattr(wr, "merge_samples", orig_merge)
    res2 = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 5000}, samples=[[1, [0.6, 0.6]]]), db=db, x_device_token="tok")
    db.commit()
    assert "waveform_ack" not in res2  # the failed batch is not acked...
    assert "waveform_replay" not in res2  # ...and lazy sends no marker
    res3 = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 6000}), db=db, x_device_token="tok")
    assert res3["waveform_ack"] == 1  # only the WORKING second batch is acked (one beat later)
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()


def test_d612_invalid_ack_mode_falls_back_to_lazy_with_warning(db, event, song, device, monkeypatch, caplog):
    import logging as _logging

    _daemon_mode_ack(monkeypatch, "bogus")
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()
    with caplog.at_level(_logging.WARNING):
        res1 = device_routes.heartbeat(_beat(PLAYING, samples=[[0, [0.5, 0.5]]]), db=db, x_device_token="tok")
    assert any("WAVEFORM_ACK_MODE" in r.getMessage() and "bogus" in r.getMessage() for r in caplog.records)
    assert res1["waveform_ack"] == 0  # invalid -> lazy: committed batch acked in the same beat (R3)
    res2 = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 5000}), db=db, x_device_token="tok")
    assert res2["waveform_ack"] == 0  # no new batch -> previous ack stands
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()


# --- B3: song_changed triggers an immediate get_state at the daemon; the fresh
# report is merged into last_report_json (no wait for the next beat) ---


def test_b3_song_changed_fetches_immediate_daemon_state(db, event, song, device, monkeypatch):
    import json as _json

    device.last_report_json = _json.dumps({"playback": PLAYING, "audio_devices": [], "loopback_available": True})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()

    calls = []

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        calls.append((device_id, action))
        # R1: the daemon listener's get_state response is FLAT - {"ok": True, "state":
        # {playing, title, artist, position_ms, ...}} with NO nested "playback" key
        return {"ok": True, "state": {"playing": True, "title": "Neues Lied", "artist": "Andere", "position_ms": 100, "duration_ms": 10000, "shuffle": False, "loop": None}}

    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    # the immediate call runs on its own short session - bind it to the test engine
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))

    new_beat = {**PLAYING, "title": "Neues Lied", "artist": "Andere", "position_ms": 120}
    device_routes.heartbeat(_beat(new_beat), db=db, x_device_token="tok")
    db.commit()
    assert calls == [(device.id, "get_state")]
    from sqlalchemy import select as _select
    report = _json.loads(db.execute(_select(PlaybackDevice).where(PlaybackDevice.id == device.id)).scalar_one().last_report_json)
    # the fresh immediate state wins over the beat payload in the merged report
    assert report["playback"]["title"] == "Neues Lied"
    assert report["playback"]["position_ms"] == 100


def test_b3_no_song_change_no_immediate_fetch(db, event, song, device, monkeypatch):
    import json as _json

    device.last_report_json = _json.dumps({"playback": PLAYING})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()

    calls = []

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        calls.append(action)
        return {"ok": True, "state": {}}

    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))
    device_routes.heartbeat(_beat({**PLAYING, "position_ms": 4000}), db=db, x_device_token="tok")
    assert calls == []  # same song -> no immediate get_state


def test_d629_analysis_stored_without_open_session(db, event, song, device, monkeypatch):
    # D-629: daemon-reported key/mode/bpm are stored even when no recording session is open
    # yet (e.g. a paused beat of a recording-needed song) - previously they were dropped
    # without a session, so tonality/BPM were missing whenever the session opened late
    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    monkeypatch.setattr(live_hub, "publish", lambda e, d: None)
    # paused beat: song_changed but not playing -> D-634: the session OPENS anyway (mode
    # from the row), so D-592 samples merge from the first playing beat on
    beat = _beat({"playing": False, "title": "Testlied", "artist": "Künstler", "position_ms": 0})
    beat["track_key"] = 5
    beat["track_mode"] = 1
    beat["bpm"] = 111.0
    device_routes.heartbeat(beat, db=db, x_device_token="tok")
    db.commit()
    assert (event.id, "trk-rec") in device_routes._wf_sessions  # D-634: session open despite playing=false
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row is not None and row.track_key == 5 and row.track_mode == 1 and abs(row.bpm - 111.0) < 1e-6
    # a complete row (mode None) is still NEVER overwritten without a session (D-592)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    assert wr.finalize_recording(db, event.id, "trk-rec", 10000) == "complete"
    db.commit()
    device_routes._wf_sessions.clear()
    beat2 = _beat({"playing": False, "title": "Testlied", "artist": "Künstler", "position_ms": 0})
    beat2["track_key"] = 7
    beat2["track_mode"] = 0
    beat2["bpm"] = 99.0
    device_routes.heartbeat(beat2, db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row.track_key == 5 and row.track_mode == 1 and abs(row.bpm - 111.0) < 1e-6  # unchanged
    device_routes._wf_sessions.clear()



def test_d630_song_change_publishes_track_change_sse(db, event, song, device, monkeypatch):
    # D-630: on a song change the heartbeat pushes a dedicated "track_change" SSE event
    # (title/artist/playing/position + matched song identity) immediately - the frontend
    # applies it without waiting for the next poll; no song change -> no event
    import json as _json

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []

    def fake_publish(e, d):
        # D-632: capture the COMMITTED last_report_json at publish time - the device-row
        # write must already have landed when "track_change" goes out
        from sqlalchemy import select
        dev = db.execute(select(PlaybackDevice).where(PlaybackDevice.id == device.id)).scalar_one()
        title = None
        try:
            title = _json.loads(dev.last_report_json or "{}").get("playback", {}).get("title")
        except Exception:
            title = None
        events.append((e, d, title))

    monkeypatch.setattr(live_hub, "publish", fake_publish)
    # B3 immediate get_state runs inline in tests - stub the daemon client
    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        return {"ok": True, "state": {}}

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))
    # second song so the identity match has a track id
    db.add(Song(event_id=event.id, spotify_track_id="trk-rec2", title="Anderer", artist="Andere",
                duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    device.last_report_json = _json.dumps({"playback": PLAYING, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    new_beat = {**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 100}
    device_routes.heartbeat(_beat(new_beat), db=db, x_device_token="tok")
    db.commit()
    tc = [(d, t) for e, d, t in events if e == "track_change"]
    assert len(tc) == 1
    assert tc[0][0]["title"] == "Anderer" and tc[0][0]["artist"] == "Andere"
    assert tc[0][0]["playing"] is True and tc[0][0]["position_ms"] == 100
    assert tc[0][0]["spotify_track_id"] == "trk-rec2" and tc[0][0]["song_id"] is not None
    # D-632: when "track_change" was published, last_report_json was ALREADY committed
    # with the new song - the frontend's immediate refetch therefore sees the new state
    assert tc[0][1] == "Anderer", f"D-632: track_change published before the device-row commit: {tc[0][1]!r}"
    # same song again -> no track_change event
    events.clear()
    device_routes.heartbeat(_beat({**new_beat, "position_ms": 200}), db=db, x_device_token="tok")
    assert not [e for e, _d, _t in events if e == "track_change"]
    device_routes._wf_sessions.clear()


def test_d633_waveform_finalized_sse_on_play_end(db, event, song, device, monkeypatch):
    # D-633: when a song change ends the previous track's play, the background write
    # commits the finalization and publishes "waveform_finalized" {track, status} AFTER
    # the commit, so the frontend can refetch that track's final waveform batch
    import json as _json

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        return {"ok": True, "state": {}}

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))
    # second song + a growing row for the first song (50 of 100 blocks -> partial)
    db.add(Song(event_id=event.id, spotify_track_id="trk-rec2", title="Anderer", artist="Andere",
                duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(50)])
    device.last_report_json = _json.dumps({"playback": PLAYING, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    device_routes.heartbeat(_beat({**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 100}), db=db, x_device_token="tok")
    db.commit()
    fin = [d for e, d in events if e == "waveform_finalized"]
    assert fin == [{"spotify_track_id": "trk-rec", "status": "partial"}], f"D-633: finalized SSE after commit: {events}"
    row = wr.get_recording(db, event.id, "trk-rec")
    assert row is not None and row.status == "partial"
    device_routes._wf_sessions.clear()


def test_d633_stale_growing_rows_finalized_on_unmatched_change(db, event, song, device, monkeypatch):
    # D-633: song change where the PREVIOUS playback matches no song -> stale "growing"
    # rows (except the new track's) are finalized anyway (warn-logged), none stays growing
    import json as _json

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    monkeypatch.setattr(live_hub, "publish", lambda e, d: None)
    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        return {"ok": True, "state": {}}

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))
    db.add(Song(event_id=event.id, spotify_track_id="trk-rec2", title="Anderer", artist="Andere",
                duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    # growing row for an unknown track (no Song row matches "Unbekannt")
    wr.merge_samples(db, event.id, "trk-unknown", 10000, [[i, [0.5, 0.5]] for i in range(10)])
    device.last_report_json = _json.dumps({"playback": {"playing": True, "title": "Unbekannt", "artist": "Niemand", "position_ms": 500}, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    device_routes.heartbeat(_beat({**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 100}), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-unknown")
    assert row is not None and row.status in ("partial", "complete"), f"D-633: stale growing row must be finalized: {row.status}"
    device_routes._wf_sessions.clear()


def test_d634_session_opens_on_change_beat_without_playing(db, event, song, device, monkeypatch):
    # D-634: the change beat with playing=false (transition phase at song end) opens the
    # recording session (mode from the row) and does NOT end it in the same beat, so the
    # first playing beat can merge samples (D-592)
    import json as _json

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    monkeypatch.setattr(live_hub, "publish", lambda e, d: None)
    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        return {"ok": True, "state": {}}

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(10)])
    device.last_report_json = _json.dumps({"playback": {"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 7000}, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    device_routes.heartbeat(_beat({"playing": False, "title": "Testlied", "artist": "Künstler", "position_ms": 0}), db=db, x_device_token="tok")
    db.commit()
    assert (event.id, "trk-rec") in device_routes._wf_sessions, "D-634: session must be open after the change beat even without playing"
    device_routes._wf_sessions.clear()


def test_d636_track_change_sse_carries_new_song_record_fields_and_blocks_delta_track_id(db, event, song, device, monkeypatch):
    # D-636: the "track_change" SSE event carries the NEW song's waveform_record_mode /
    # waveform_recording_status (session-else-row, same as /api/public/status), so the
    # frontend marks the new song as recording immediately and a stale poll answer cannot
    # re-import the old song's live fields; every "blocks" delta carries its
    # spotify_track_id so the frontend can skip deltas of another song
    import json as _json

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        return {"ok": True, "state": {}}

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))
    db.add(Song(event_id=event.id, spotify_track_id="trk-rec2", title="Anderer", artist="Andere",
                duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    # old song has a growing row (status visible in the event of the NEW song? no - the new
    # song has NO row -> mode "initial", status None)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(10)])
    device.last_report_json = _json.dumps({"playback": PLAYING, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    device_routes.heartbeat(_beat({**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 100},
                                  samples=[[0, [0.4, 0.4]], [1, [0.4, 0.4]]]), db=db, x_device_token="tok")
    db.commit()
    tc = [d for e, d in events if e == "track_change"]
    assert len(tc) == 1
    # D-636: record mode of the NEW song (no row -> "initial"), not the old song's mode
    assert tc[0]["waveform_record_mode"] == "initial", f"D-636: track_change must carry the new song's record mode: {tc[0]}"
    assert tc[0]["waveform_recording_status"] is None, f"D-636: new song without row has status None: {tc[0]}"
    blocks = [d for e, d in events if e == "blocks"]
    assert blocks, "D-636: a blocks delta must be published on the change beat"
    assert all(d.get("spotify_track_id") == "trk-rec2" for d in blocks), f"D-636: blocks delta must carry the new track id: {blocks}"
    # a second beat of the new song: delta identity stays the new track
    events.clear()
    device_routes.heartbeat(_beat({**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 300},
                                  samples=[[2, [0.4, 0.4]]]), db=db, x_device_token="tok")
    db.commit()
    blocks = [d for e, d in events if e == "blocks"]
    assert blocks and all(d.get("spotify_track_id") == "trk-rec2" for d in blocks), f"D-636: later deltas keep the track id: {blocks}"
    device_routes._wf_sessions.clear()


def test_d636_track_change_sse_record_mode_of_complete_new_song_is_none(db, event, song, device, monkeypatch):
    # D-636: a song change to a COMPLETE song (full raster -> mode None) must publish
    # waveform_record_mode None - the frontend must not mark it as recording
    import json as _json

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        return {"ok": True, "state": {}}

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))
    db.add(Song(event_id=event.id, spotify_track_id="trk-rec2", title="Anderer", artist="Andere",
                duration_ms=10000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    # complete row for the new song: 100 blocks of 10 s -> coverage 1.0 -> mode None
    wr.merge_samples(db, event.id, "trk-rec2", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    wr.finalize_recording(db, event.id, "trk-rec2", 10000)
    db.commit()
    device.last_report_json = _json.dumps({"playback": PLAYING, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    device_routes.heartbeat(_beat({**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 100}), db=db, x_device_token="tok")
    db.commit()
    tc = [d for e, d in events if e == "track_change"]
    assert len(tc) == 1
    assert tc[0]["waveform_record_mode"] is None, f"D-636: complete new song -> record mode None: {tc[0]}"
    assert tc[0]["waveform_recording_status"] == "complete", f"D-636: complete new song -> status complete: {tc[0]}"
    device_routes._wf_sessions.clear()


async def test_f1f2_song_change_after_fully_recorded_song_keeps_new_song_live_fields(db, event, song, device, monkeypatch):
    # F1/F2: song A ("trk-rec") was played to the end with an active recording; the change
    # beat to song B ("trk-rec2", no row -> mode "initial") must publish a track_change SSE
    # carrying the NEW song's record mode/status and blocks deltas carrying the NEW track id,
    # and /api/public/status right after the change must report B as recording with its live
    # blocks - so the frontend renders the growing live wave of the new song
    import json as _json

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        return {"ok": True, "state": {}}

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))
    db.add(Song(event_id=event.id, spotify_track_id="trk-rec2", title="Anderer", artist="Andere",
                duration_ms=10000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    device.last_report_json = _json.dumps({"playback": {"playing": False, "title": "", "position_ms": 0}, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    # song A plays and records in full (100 blocks of the 10 s song)
    device_routes.heartbeat(_beat(PLAYING, samples=[[i, [0.5, 0.5]] for i in range(10)]), db=db, x_device_token="tok")
    db.commit()
    for pos in (4000, 7000, 9900):
        lo = 10 * (pos // 1000)
        device_routes.heartbeat(_beat({**PLAYING, "position_ms": pos}, samples=[[i, [0.5, 0.5]] for i in range(lo, min(lo + 30, 100))]), db=db, x_device_token="tok")
        db.commit()
    row_a = wr.get_recording(db, event.id, "trk-rec")
    assert row_a is not None and row_a.status == "growing"
    events.clear()
    # song change to B, first blocks of B in the same beat
    device_routes.heartbeat(_beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 200},
                                  samples=[[i, [0.4, 0.4]] for i in range(5)]), db=db, x_device_token="tok")
    db.commit()
    tc = [d for e, d in events if e == "track_change"]
    assert len(tc) == 1, f"F1: exactly one track_change event: {events}"
    assert tc[0]["spotify_track_id"] == "trk-rec2"
    assert tc[0]["waveform_record_mode"] == "initial", f"F1: track_change carries the NEW song's record mode: {tc[0]}"
    assert tc[0]["waveform_recording_status"] is None, f"F1: new song without row has status None: {tc[0]}"
    blocks = [d for e, d in events if e == "blocks"]
    assert blocks and all(d.get("spotify_track_id") == "trk-rec2" for d in blocks), f"F1: change-beat deltas carry the new track id: {blocks}"
    fin = [d for e, d in events if e == "waveform_finalized"]
    assert any(d.get("spotify_track_id") == "trk-rec" for d in fin), f"F2: old song's play finalized on the change beat: {fin}"
    # status right after the change: the new song is recording with its live blocks
    res = await public_routes.public_status(db=db)
    cur = res["current"]
    assert cur["spotify_track_id"] == "trk-rec2"
    assert cur["waveform_record_mode"] == "initial", f"F1: status reports the new song's record mode: {cur['waveform_record_mode']}"
    assert cur["waveform_recording_status"] == "growing"
    assert len(cur["waveform_live"]) == 5, f"F1: status carries the new song's live blocks: {cur['waveform_live']}"
    # next beat of B: delta still carries the new track id, live grows
    events.clear()
    device_routes.heartbeat(_beat({"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 800},
                                  samples=[[i, [0.4, 0.4]] for i in range(5, 12)]), db=db, x_device_token="tok")
    db.commit()
    blocks = [d for e, d in events if e == "blocks"]
    assert blocks and all(d.get("spotify_track_id") == "trk-rec2" for d in blocks), f"F1: later deltas keep the new track id: {blocks}"
    res = await public_routes.public_status(db=db)
    assert res["current"]["spotify_track_id"] == "trk-rec2" and len(res["current"]["waveform_live"]) == 12
    device_routes._wf_sessions.clear()


def test_d639_f1_complete_old_song_then_new_recording_shows_new_live_wave(db, event, song, device, monkeypatch):
    # D-639/F1 acceptance: the old song played to the end (recording COMPLETE, SSE
    # "waveform_finalized"), then a new record-needed song starts - the track_change event
    # must carry the NEW song's record mode, the blocks delta must carry the NEW track id,
    # and the status snapshot's waveform_live must contain exactly the new song's blocks
    # (not the old song's wave, not empty)
    import json as _json

    from app.services import live as live_hub

    _daemon_mode(monkeypatch)
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    import app.db as app_db
    import app.services.playback.daemon_client as dc
    from sqlalchemy.orm import sessionmaker

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        return {"ok": True, "state": {}}

    monkeypatch.setattr(dc, "daemon_action", fake_daemon_action)
    monkeypatch.setattr(app_db, "get_session_factory", lambda: sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False))
    # new song B: record-needed (no recording row -> mode "initial")
    db.add(Song(event_id=event.id, spotify_track_id="trk-rec2", title="Anderer", artist="Andere",
                duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    # old song A: COMPLETE recording (full raster of 100 blocks for 10000 ms)
    wr.merge_samples(db, event.id, "trk-rec", 10000, [[i, [0.5, 0.5]] for i in range(100)])
    wr.finalize_recording(db, event.id, "trk-rec", 10000)
    assert wr.get_recording(db, event.id, "trk-rec").status == "complete"
    device.last_report_json = _json.dumps({"playback": PLAYING, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    # change beat to B with B's first samples
    device_routes.heartbeat(_beat({**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 100},
                                  samples=[[0, [0.4, 0.4]], [1, [0.4, 0.4]]]), db=db, x_device_token="tok")
    db.commit()
    tc = [d for e, d in events if e == "track_change"]
    assert len(tc) == 1, f"F1: exactly one track_change event expected: {events}"
    assert tc[0]["spotify_track_id"] == "trk-rec2"
    assert tc[0]["waveform_record_mode"] == "initial", f"F1: track_change must carry the NEW song's record mode: {tc[0]}"
    blocks = [d for e, d in events if e == "blocks"]
    assert blocks and all(d.get("spotify_track_id") == "trk-rec2" for d in blocks), f"F1: blocks delta must carry the new track id: {blocks}"
    fin = [d for e, d in events if e == "waveform_finalized"]
    assert fin == [{"spotify_track_id": "trk-rec", "status": "complete"}], f"F1: old song finalized as complete: {fin}"
    # the status snapshot for the new current song carries exactly B's live blocks
    from app.routes.public import _live_snapshot

    snap = _live_snapshot(db)
    assert snap["spotify_track_id"] == "trk-rec2"
    assert snap["waveform_record_mode"] == "initial", f"F1: status must report the new song's record mode: {snap}"
    assert snap["waveform_live"] == {"0": [0.4, 0.4], "1": [0.4, 0.4]}, f"F1: waveform_live must contain exactly the new song's blocks: {snap['waveform_live']}"
    assert snap["blocks_collected"] == 2
    device_routes._wf_sessions.clear()


# --- D-640: a waveform_ack must never cross a track change ---


def test_d640_lazy_change_beat_does_not_deliver_old_song_ack(db, event, song, device, monkeypatch):
    # D-640: with WAVEFORM_ACK_MODE=lazy the response of the track-change beat acked the
    # PREVIOUS beat's batch - a slot of the OLD song whose index is only valid on the old
    # track's raster (e.g. 99 of a 100-block song). It must be discarded, not delivered:
    # the change-beat response carries only the NEW song's own watermark, B's samples
    # merge into B's row and the "blocks" delta starts at block index 0.
    from app.services import live as live_hub

    _daemon_mode_ack(monkeypatch, "lazy")
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))
    db.add(Song(event_id=event.id, spotify_track_id="trk-rec2", title="Anderer", artist="Andere",
                duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    device.last_report_json = json.dumps({"playback": PLAYING, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    # song A plays to its end: last batch carries blocks 95..99 (old raster max = 99)
    res1 = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 9900},
                                         samples=[[i, [0.5, 0.5]] for i in range(95, 100)]), db=db, x_device_token="tok")
    db.commit()
    assert res1["waveform_ack"] == 99  # R3: A's committed batch acked in the same beat
    # change beat to B (record-needed, no row yet) with B's first samples at block 0..1
    events.clear()
    res2 = device_routes.heartbeat(_beat({**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 100},
                                         samples=[[0, [0.4, 0.4]], [1, [0.4, 0.4]]]), db=db, x_device_token="tok")
    db.commit()
    # RED before the fix: res2 carried the OLD song's index 99; the ack must stay on B's raster
    assert res2.get("waveform_ack") == 1, f"D-640: change-beat ack must be B's own watermark 1, not the old song's 99: {res2.get('waveform_ack')}"
    # B's samples merged into B's row, transport started at block index 0
    row_b = wr.get_recording(db, event.id, "trk-rec2")
    assert row_b is not None and wr._load_blocks(row_b) == {0: [0.4, 0.4], 1: [0.4, 0.4]}
    blocks = [d for e, d in events if e == "blocks"]
    assert blocks and all(d.get("spotify_track_id") == "trk-rec2" for d in blocks), f"D-640: blocks delta must carry the new track id: {blocks}"
    assert blocks and min(int(s[0]) for s in blocks[0]["samples"]) == 0, f"D-640: B's transport must start at block 0: {blocks}"
    # the next beat of B acks only B's slot - never the old raster again
    res3 = device_routes.heartbeat(_beat({**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 300},
                                        samples=[[2, [0.4, 0.4]]]), db=db, x_device_token="tok")
    db.commit()
    assert res3.get("waveform_ack") == 2, f"D-640: later beats ack only the new track's watermark: {res3.get('waveform_ack')}"
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()


def test_d640_lazy_change_to_unmatched_track_discards_pending_slot(db, event, song, device, monkeypatch):
    # D-640 defensive case: the new track matches NO playlist song (wf_song is None, the
    # ack logic does not run on that beat) - the old song's pending slot must still be
    # discarded, so a later beat can never receive the stale old-raster index
    _daemon_mode_ack(monkeypatch, "lazy")
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()
    db.add(Song(event_id=event.id, spotify_track_id="trk-rec2", title="Anderer", artist="Andere",
                duration_ms=8000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    device.last_report_json = json.dumps({"playback": PLAYING, "audio_devices": []})
    device.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    res1 = device_routes.heartbeat(_beat({**PLAYING, "position_ms": 9900},
                                         samples=[[i, [0.5, 0.5]] for i in range(95, 100)]), db=db, x_device_token="tok")
    db.commit()
    assert res1["waveform_ack"] == 99
    assert device_routes._wf_ack_pending.get(device.id, {}).get("ack") == 99  # A's slot parked
    # change to a title that matches no playlist song: no ack logic runs, slot must die here
    res2 = device_routes.heartbeat(_beat({**PLAYING, "title": "Unbekannt", "artist": "X", "position_ms": 50}),
                                    db=db, x_device_token="tok")
    db.commit()
    assert "waveform_ack" not in res2
    assert device_routes._wf_ack_pending == {}, f"D-640: pending slot of the old song must be discarded on the change beat: {device_routes._wf_ack_pending}"
    # the next matched beat (B) must not receive the stale old-raster index either
    res3 = device_routes.heartbeat(_beat({**PLAYING, "title": "Anderer", "artist": "Andere", "position_ms": 100},
                                         samples=[[0, [0.4, 0.4]]]), db=db, x_device_token="tok")
    db.commit()
    assert res3.get("waveform_ack") == 0, f"D-640: stale slot survived into a later beat: {res3.get('waveform_ack')}"
    device_routes._wf_sessions.clear()
    device_routes._wf_ack_pending.clear()
