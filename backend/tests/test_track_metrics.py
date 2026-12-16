"""D-549: track metrics (median_dbfs, dynamics_db, silence_share, energy_score,
intro_peak_db) computed exclusively from the raw [l, r] RMS blocks of a daemon
recording, the TrackCache mirror with measurement-history median, and the API fields
(waveform_energy in status/SSE snapshot, energies map in /api/public/waveforms).

No real Spotify call anywhere (S-03).
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models import Song, TrackCache, TrackWaveformRecording
from app.services import waveform_recording as wr
from app.timeutil import to_iso


def _blocks(levels: list[float], start: int = 0) -> list:
    """[idx, [l, r]] samples with both channels at the given mono level."""
    return [[i, [lv, lv]] for i, lv in enumerate(levels, start=start)]


@pytest.fixture()
def song(db, event):
    s = Song(event_id=event.id, spotify_track_id="trk-m", title="Metrik", artist="Künstler",
             duration_ms=10000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
             position_in_playlist=1)
    db.add(s)
    db.commit()
    return s


# --- compute_track_metrics: pure calculation from raw blocks ---


def test_metrics_empty_blocks_all_none():
    m = wr.compute_track_metrics({})
    assert m == {"median_dbfs": None, "dynamics_db": None, "silence_share": None, "energy_score": None, "intro_peak_db": None}


def test_metrics_known_values_from_raw_pairs(db, event, song):
    # 10 blocks at level 0.5 -> dBFS = 20*log10(0.5) each; plus a silent block 0.001
    blocks = {i: [0.5, 0.5] for i in range(10)}
    blocks[10] = [0.001, 0.001]  # silent (< SILENCE_FLOOR), still a present block
    m = wr.compute_track_metrics(blocks)
    expected_db = 20 * math.log10(0.5)
    assert m["median_dbfs"] == pytest.approx(expected_db)
    assert m["dynamics_db"] == pytest.approx(0.0)  # all non-silent blocks equal
    assert m["silence_share"] == pytest.approx(1 / 11)
    assert m["intro_peak_db"] == pytest.approx(expected_db)  # window 0..49 covers all
    assert isinstance(m["energy_score"], int) and 0 <= m["energy_score"] <= 100
    # exact formula: loud=(m+60)/60, dyn=0, sil=1/11
    loud = (expected_db + 60) / 60
    expected_energy = max(0, min(100, round(70 * loud - 20 * (1 / 11))))
    assert m["energy_score"] == expected_energy


def test_metrics_all_silent_falls_back_to_all_blocks(db, event, song):
    blocks = {i: [0.001, 0.001] for i in range(5)}
    m = wr.compute_track_metrics(blocks)
    # no non-silent blocks: median over ALL present blocks, dynamics None
    assert m["median_dbfs"] == pytest.approx(20 * math.log10(0.001))
    assert m["dynamics_db"] is None
    assert m["silence_share"] == pytest.approx(1.0)
    assert m["energy_score"] is not None  # median + silence known -> energy computable


def test_metrics_zero_level_block_yields_no_dbfs_but_counts_silent():
    blocks = {0: [0.0, 0.0], 1: [0.5, 0.5]}
    m = wr.compute_track_metrics(blocks)
    assert m["median_dbfs"] == pytest.approx(20 * math.log10(0.5))  # only block 1 has a dBFS value
    assert m["silence_share"] == pytest.approx(0.5)


def test_metrics_intro_window_only_first_50_blocks():
    blocks = {i: [0.1, 0.1] for i in range(100)}
    blocks[10] = [0.9, 0.9]  # loud peak inside the intro window
    blocks[60] = [1.0, 1.0]  # louder peak OUTSIDE the window (block 60 > 49)
    m = wr.compute_track_metrics(blocks)
    assert m["intro_peak_db"] == pytest.approx(20 * math.log10(0.9))
    assert m["median_dbfs"] == pytest.approx(20 * math.log10(0.1), abs=0.5)


def test_metrics_intro_window_empty_is_none():
    blocks = {100: [0.5, 0.5]}  # only a block outside 0..49
    m = wr.compute_track_metrics(blocks)
    assert m["intro_peak_db"] is None
    assert m["median_dbfs"] == pytest.approx(20 * math.log10(0.5))


def test_energy_score_monotonic_and_bounded():
    base = {i: [0.5, 0.5] for i in range(20)}
    louder = {i: [0.8, 0.8] for i in range(20)}
    assert wr.compute_track_metrics(louder)["energy_score"] > wr.compute_track_metrics(base)["energy_score"]
    # higher dynamics -> higher score
    dyn = dict(base)
    for i in range(0, 20, 2):
        dyn[i] = [0.9, 0.9]
    assert wr.compute_track_metrics(dyn)["energy_score"] >= wr.compute_track_metrics(base)["energy_score"]
    # higher silence share -> lower score
    silent = dict(base)
    for i in range(10):
        silent[i] = [0.001, 0.001]
    assert wr.compute_track_metrics(silent)["energy_score"] < wr.compute_track_metrics(base)["energy_score"]
    for lv in (0.01, 0.1, 0.5, 0.9):
        e = wr.compute_track_metrics({i: [lv, lv] for i in range(30)})["energy_score"]
        assert isinstance(e, int) and 0 <= e <= 100


def test_metrics_use_raw_not_normalized_values(db, event, song):
    """Proof the metrics come from the raw 0..1 [l, r] blocks, not from a normalized
    0..255 raster: a stored raw pair [0.25, 0.75] has level 0.5 -> exactly 20*log10(0.5),
    while any 0..255 normalization would map it elsewhere."""
    blocks = {i: [0.25, 0.75] for i in range(10)}
    m = wr.compute_track_metrics(blocks)
    assert m["median_dbfs"] == pytest.approx(20 * math.log10(0.5))
    assert m["median_dbfs"] != pytest.approx(20 * math.log10(127.5))  # normalized value would differ


# --- recomputation points: merge (live), finalize, full_revalidation ---


def test_merge_samples_recomputes_metrics_live(db, event, song):
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks([0.5] * 10))
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    assert row.median_dbfs == pytest.approx(20 * math.log10(0.5))
    assert row.energy_score is not None
    # a second merge with louder blocks moves the live metrics (full recompute, not incremental)
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks([0.9] * 5, start=10))
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    levels = [0.5] * 10 + [0.9] * 5
    expected_median = 20 * math.log10(sorted(levels)[len(levels) // 2 - 1] if len(levels) % 2 == 0 else sorted(levels)[len(levels) // 2])
    assert row.median_dbfs == pytest.approx(20 * math.log10(0.5), abs=1.0)  # median still dominated by 0.5 blocks
    assert row.intro_peak_db == pytest.approx(20 * math.log10(0.9))


def test_finalize_recomputes_and_mirrors_to_track_cache(db, event, song):
    db.add(TrackCache(spotify_track_id="trk-m", title="Metrik", artist="Künstler", duration_ms=10000, fetched_at=to_iso(datetime.now(timezone.utc))))
    db.commit()
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks([0.5] * 100))
    db.commit()
    status = wr.finalize_recording(db, event.id, "trk-m", 10000)
    db.commit()
    assert status == "complete"
    row = wr.get_recording(db, event.id, "trk-m")
    cache = db.get(TrackCache, "trk-m")
    assert cache.energy_score == row.energy_score
    assert cache.median_dbfs == pytest.approx(row.median_dbfs)
    # complete -> history removed, only the last value remains
    assert cache.metrics_history == "{}"


def test_revalidation_history_median_and_clear_on_complete(db, event, song):
    db.add(TrackCache(spotify_track_id="trk-m", title="Metrik", artist="Künstler", duration_ms=2000, fetched_at=to_iso(datetime.now(timezone.utc))))
    db.commit()
    # initial recording: 20 blocks at 0.5 (duration 2000 ms -> 20 blocks expected)
    wr.merge_samples(db, event.id, "trk-m", 2000, _blocks([0.5] * 20))
    db.commit()
    wr.finalize_recording(db, event.id, "trk-m", 2000)  # complete -> mirror, history cleared
    db.commit()
    cache = db.get(TrackCache, "trk-m")
    assert cache.energy_score is not None and cache.metrics_history == "{}"
    # reopen the row as partial so a full_revalidation runs, then revalidate with 0.9 blocks
    row = wr.get_recording(db, event.id, "trk-m")
    row.status = "partial"
    db.commit()
    wr.apply_revalidation(db, event.id, "trk-m", _blocks([0.9] * 20))
    db.commit()
    cache = db.get(TrackCache, "trk-m")
    hist = json.loads(cache.metrics_history)
    assert len(hist["metrics"]) == 1  # one measurement per revalidation run
    # two measurements in history? no - the complete run cleared it, so this run seeds one entry
    # now a second revalidation adds a second measurement -> per-field median over both
    wr.apply_revalidation(db, event.id, "trk-m", _blocks([0.7] * 20))
    db.commit()
    cache = db.get(TrackCache, "trk-m")
    hist = json.loads(cache.metrics_history)
    assert len(hist["metrics"]) == 2
    e0, e1 = hist["metrics"][0][3], hist["metrics"][1][3]
    # per-field median over both measurements (2 values -> their mean)
    assert cache.energy_score == pytest.approx((e0 + e1) / 2)
    # after the row is complete again the history is dropped and the latest value stays
    row = wr.get_recording(db, event.id, "trk-m")
    wr.finalize_recording(db, event.id, "trk-m", 2000)
    db.commit()
    cache = db.get(TrackCache, "trk-m")
    assert cache.metrics_history == "{}"
    assert cache.energy_score == wr.get_recording(db, event.id, "trk-m").energy_score


def test_revalidation_recomputes_metrics_from_merged_raw_blocks(db, event, song):
    """After a full_revalidation the metrics reflect the MERGED raw blocks (full
    recompute from the stored raw values, never incremental, never normalized)."""
    wr.merge_samples(db, event.id, "trk-m", 2000, _blocks([0.5] * 20))
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    row.status = "partial"
    db.commit()
    wr.apply_revalidation(db, event.id, "trk-m", _blocks([0.9] * 20))  # 2nd measurement -> mean 0.7 per block
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    blocks = wr._load_blocks(row)
    assert blocks[0] == pytest.approx([0.7, 0.7])
    assert row.median_dbfs == pytest.approx(20 * math.log10(0.7), abs=0.05)


# --- API fields ---


def _daemon_mode(monkeypatch):
    from types import SimpleNamespace

    fake = lambda: SimpleNamespace(waveform_source="daemon")
    monkeypatch.setattr("app.routes.public.get_settings", fake)
    monkeypatch.setattr("app.routes.device.get_settings", fake)


def test_waveforms_endpoint_serves_energies_map(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks([0.5] * 100))
    db.commit()
    wr.finalize_recording(db, event.id, "trk-m", 10000)
    db.commit()
    from app.routes.public import public_waveforms

    out = public_waveforms(ids="trk-m", db=db)
    assert out["energies"]["trk-m"] == wr.get_recording(db, event.id, "trk-m").energy_score


def test_waveforms_endpoint_energies_empty_in_api_mode(db, event, song, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr("app.routes.public.get_settings", lambda: SimpleNamespace(waveform_source="api"))
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks([0.5] * 100))
    db.commit()
    from app.routes.public import public_waveforms

    out = public_waveforms(ids="trk-m", db=db)
    assert out["energies"] == {}


def test_live_waveform_carries_energy(db, event, song):
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks([0.5] * 10))
    db.commit()
    live = wr.live_waveform(db, event.id, "trk-m")
    assert live["energy"] == wr.get_recording(db, event.id, "trk-m").energy_score
    assert wr.live_waveform(db, event.id, "nope")["energy"] is None


def test_status_and_sse_snapshot_carry_waveform_energy(db, event, song, monkeypatch):
    _daemon_mode(monkeypatch)
    from types import SimpleNamespace

    from app.routes import device as device_routes
    from app.models import AppSetting, PlaybackDevice
    from app.services.playback import hash_token

    now = datetime.now(timezone.utc)
    dev = PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(now),
                         spotify_process_status="running",
                         last_report_json=json.dumps({"playback": {"playing": True, "title": "Metrik", "artist": "Künstler", "position_ms": 500}}),
                         restart_on_exit=1, listener_address="10.0.0.1:9753", created_at=to_iso(now))
    db.add(dev)
    db.add(AppSetting(key="watchdog_last", value=json.dumps({"ts": to_iso(now), "warnings": [], "playing": True, "current_track": "trk-m", "progress_ms": 500})))
    db.commit()
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks([0.5] * 10))
    db.commit()

    from app.routes.public import _live_snapshot, public_status
    import asyncio

    snap = _live_snapshot(db)
    assert snap["waveform_energy"] == wr.get_recording(db, event.id, "trk-m").energy_score
    status = asyncio.run(public_status(db=db))
    assert status["current"]["waveform_energy"] == snap["waveform_energy"]


def test_reset_recording_clears_metrics(db, event, song):
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks([0.5] * 100))
    db.commit()
    wr.finalize_recording(db, event.id, "trk-m", 10000)
    row = wr.get_recording(db, event.id, "trk-m")
    row.status = "invalidated"
    db.commit()
    assert wr.reset_recording_for_rerecord(db, event.id, "trk-m") is True
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    assert row.energy_score is None and row.median_dbfs is None and row.intro_peak_db is None
