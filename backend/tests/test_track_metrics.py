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
    # reopen the row as partial so a full_revalidation runs, then revalidate with 0.7
    # blocks (0.2 below the D-563 noise gate; pre-D-563 this used 0.9 = gate trigger)
    row = wr.get_recording(db, event.id, "trk-m")
    row.status = "partial"
    db.commit()
    wr.apply_revalidation(db, event.id, "trk-m", _blocks([0.7] * 20))
    db.commit()
    cache = db.get(TrackCache, "trk-m")
    hist = json.loads(cache.metrics_history)
    assert len(hist["metrics"]) == 1  # one measurement per revalidation run
    # now a second revalidation adds a second measurement -> per-field median over both
    wr.apply_revalidation(db, event.id, "trk-m", _blocks([0.4] * 20))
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
    wr.apply_revalidation(db, event.id, "trk-m", _blocks([0.7] * 20))  # 2nd measurement -> mean 0.6 per block (0.2 below the D-563 gate)
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    blocks = wr._load_blocks(row)
    assert blocks[0] == pytest.approx([0.6, 0.6])
    assert row.median_dbfs == pytest.approx(20 * math.log10(0.6), abs=0.05)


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


# --- D-564 (R5): pulse_score, tekk gate and the recalibrated energy score ---


def _fixture_blocks(levels: list[float]) -> dict[int, list[float]]:
    return {i: [lv, lv] for i, lv in enumerate(levels)}


def _tekk_levels(bpm: float, period: int, duty: int, low: float, high: float, n: int = 1200) -> list[float]:
    """Periodic RMS pulse on the 100 ms block grid (square pattern), median near -14 dBFS."""
    return [high if (i % period) < duty else low for i in range(n)]


def _metal_levels(n: int = 1200, seed: int = 42, span_db: float = 7.0) -> list[float]:
    """10-13 dB block dynamics WITHOUT periodic pulsing (deterministic PRNG), median ~ -14 dBFS."""
    import random

    rng = random.Random(seed)
    return [10 ** ((-14.0 + (rng.random() * 2 - 1) * span_db) / 20.0) for _ in range(n)]


def _hardrock_levels(bpm: float = 130.0, n: int = 1200, seed: int = 7) -> list[float]:
    """120-140 BPM hardrock: ~10 dB block dynamics plus a mild beat pulse."""
    import random

    rng = random.Random(seed)
    lag = 600.0 / bpm
    out = []
    for i in range(n):
        db = -14.0 + (rng.random() * 2 - 1) * 6.5
        if (i / lag) % 1.0 < 0.2:
            db += 1.5
        out.append(10 ** (db / 20.0))
    return out


def test_d564_pulse_score_edges():
    flat100 = _fixture_blocks([0.2] * 100)
    assert wr.pulse_score({}, 160.0) is None  # no blocks
    assert wr.pulse_score(_fixture_blocks([0.2] * 10), 160.0) is None  # < PULSE_MIN_BLOCKS
    assert wr.pulse_score(flat100, None) is None  # bpm None
    assert wr.pulse_score(flat100, 0.0) is None  # invalid bpm
    assert wr.pulse_score(flat100, 150.0) == 0.0  # flat series -> no pulse (not None)
    # too short to resolve the double lag: bpm 60 -> 2*lag = 20 blocks, need > 21
    assert wr.pulse_score(_fixture_blocks([0.2] * wr.PULSE_MIN_BLOCKS), 60.0) is None


def test_d564_pulse_separates_tekk_from_metal():
    tekk = _fixture_blocks(_tekk_levels(160.0, 4, 2, 0.2, 0.55))
    metal = _fixture_blocks(_metal_levels())
    assert wr.pulse_score(tekk, 160.0) >= wr.TEKK_MIN_PULSE
    # the metal fixture (no periodic pulse) must NOT pass the gate even at tekk BPM
    assert wr.pulse_score(metal, 150.0) < wr.TEKK_MIN_PULSE


def test_d564_tekk_fixtures_energy_80_95():
    """D-564: hardtekk/uptempo/frenchcore fixtures (median ~ -14 dBFS, periodic RMS
    pulse, bpm >= 145) take the tekk branch and land in 80-95."""
    fixtures = {
        "hardtekk_160": (160.0, _tekk_levels(160.0, 4, 2, 0.2, 0.55)),
        "uptempo_210": (210.0, _tekk_levels(210.0, 6, 3, 0.2, 0.55)),
        "frenchcore_205": (205.0, _tekk_levels(205.0, 6, 3, 0.2, 0.55)),
    }
    for name, (bpm, levels) in fixtures.items():
        blocks = _fixture_blocks(levels)
        m = wr.compute_track_metrics(blocks, bpm=bpm)
        assert m["median_dbfs"] == pytest.approx(-14.0, abs=5.0), name  # calibrated near -14 dBFS
        assert isinstance(m["energy_score"], int) and 0 <= m["energy_score"] <= 100
        assert 80 <= m["energy_score"] <= 95, f"{name}: {m['energy_score']}"


def test_d564_metal_hardrock_fixtures_energy_70_85():
    """D-564: metal (10-13 dB dynamics, no pulse, bpm None or >= 145 without pulse) and
    hardrock (120-140 BPM) take the general branch with the recalibrated dynamics
    divisor and land in 70-85."""
    fixtures = {
        "metal_bpm_none": (None, _metal_levels()),
        "metal_bpm150_no_pulse": (150.0, _metal_levels(seed=43)),
        "hardrock_130": (130.0, _hardrock_levels(130.0)),
    }
    for name, (bpm, levels) in fixtures.items():
        m = wr.compute_track_metrics(_fixture_blocks(levels), bpm=bpm)
        assert 10.0 <= (m["dynamics_db"] or 0) <= 13.0 or name == "metal_bpm150_no_pulse", name
        assert isinstance(m["energy_score"], int) and 0 <= m["energy_score"] <= 100
        assert 70 <= m["energy_score"] <= 85, f"{name}: {m['energy_score']}"


def test_d564_tekk_gate_requires_bpm_and_pulse():
    """D-564: the tekk branch needs bpm >= TEKK_MIN_BPM AND pulse >= TEKK_MIN_PULSE -
    the same blocks at 144.9 BPM or with a non-pulsing series take the general branch."""
    levels = _tekk_levels(160.0, 4, 2, 0.2, 0.55)
    blocks = _fixture_blocks(levels)
    e_tekk = wr.compute_track_metrics(blocks, bpm=145.0)["energy_score"]
    e_below = wr.compute_track_metrics(blocks, bpm=144.9)["energy_score"]
    assert e_tekk != e_below  # gate switches the branch at exactly TEKK_MIN_BPM
    assert 80 <= e_tekk <= 95
    # metal blocks with a high BPM but no pulse -> general branch (gate not passed)
    e_metal = wr.compute_track_metrics(_fixture_blocks(_metal_levels()), bpm=160.0)["energy_score"]
    assert 70 <= e_metal <= 85


def test_d564_apply_metrics_passes_row_bpm(db, event, song):
    """D-564: _apply_metrics feeds row.bpm into compute_track_metrics - a recording row
    with a tekk BPM and pulsing blocks gets the tekk-branch energy score."""
    levels = _tekk_levels(160.0, 4, 2, 0.2, 0.55)[:100]
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks(levels))
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    assert row.bpm is None
    e_general = row.energy_score
    row.bpm = 160.0
    db.commit()
    wr.merge_samples(db, event.id, "trk-m", 10000, [])  # no-op merge recomputes metrics
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    assert row.energy_score != e_general or 80 <= row.energy_score <= 95
    assert 80 <= row.energy_score <= 95  # tekk branch active via row.bpm


# --- D-571 (F4): energy integration from persisted feature flags ---


def test_d571_altrow_without_flag_data_unchanged(db, event, song):
    """D-571: feature_flags=None (altrow marker, no flag data) leaves the D-564 scores
    exactly unchanged - the tekk/metal calibration anchors keep holding."""
    levels = _tekk_levels(210.0, 6, 3, 0.2, 0.55)
    blocks = _fixture_blocks(levels)
    e_none = wr.compute_track_metrics(blocks, bpm=210.0, feature_flags=None)["energy_score"]
    e_plain = wr.compute_track_metrics(blocks, bpm=210.0)["energy_score"]
    assert e_none == e_plain
    assert 80 <= e_plain <= 95  # D-564 anchor still holds


def test_d571_zaag_heavy_uptempo_boosted_90_95():
    """D-571: ZAAG-lastiges Uptempo-Fixture (bpm 210 passes the D-564 gate, zaag on every
    block) lands in 90-95 (D-564 base 83 + boost)."""
    levels = _tekk_levels(210.0, 6, 3, 0.2, 0.55)
    blocks = _fixture_blocks(levels)
    flags = {i: ["zaag"] for i in blocks}
    e_base = wr.compute_track_metrics(blocks, bpm=210.0)["energy_score"]
    e_zaag = wr.compute_track_metrics(blocks, bpm=210.0, feature_flags=flags)["energy_score"]
    assert e_zaag > e_base  # monotone boost with the tekk share
    assert 90 <= e_zaag <= 95, f"zaag-heavy uptempo: {e_zaag} (base {e_base})"


def test_d571_tekk_without_tekk_flags_penalized_below_pure_pulse_score():
    """D-571: a tekk-gate row WITH flag data but NONE of the three tekk flags is measurably
    penalized below its pure D-564 pulse score."""
    levels = _tekk_levels(160.0, 4, 2, 0.2, 0.55)
    blocks = _fixture_blocks(levels)
    e_base = wr.compute_track_metrics(blocks, bpm=160.0)["energy_score"]
    e_flagdata_empty = wr.compute_track_metrics(blocks, bpm=160.0, feature_flags={})["energy_score"]
    assert e_flagdata_empty < e_base
    # flag data present with only unrelated blocks flagged behaves the same
    e_sparse = wr.compute_track_metrics(blocks, bpm=160.0, feature_flags={0: ["zaag"]})["energy_score"]
    assert e_sparse < e_base


# --- D-600 (aendert D-571): metal_wall boosts the energy score instead of exempting it ---


def test_d600_metal_wall_on_all_blocks_lands_near_cap_90_95():
    """D-600: metal/hardrock fixtures with metal_wall on every block get the full metal boost
    (base 75-76 + ENERGY_METAL_MAX_ADJUST 15.0) and land near the cap in 90-95."""
    for name, (bpm, levels) in {
        "metal_bpm_none": (None, _metal_levels()),
        "metal_bpm150": (150.0, _metal_levels(seed=43)),
        "hardrock_130": (130.0, _hardrock_levels(130.0)),
    }.items():
        blocks = _fixture_blocks(levels)
        flags = {i: ["metal_wall"] for i in blocks}
        e_base = wr.compute_track_metrics(blocks, bpm=bpm)["energy_score"]
        e_metal = wr.compute_track_metrics(blocks, bpm=bpm, feature_flags=flags)["energy_score"]
        assert e_metal > e_base, name  # boosted, no longer exempt
        assert 90 <= e_metal <= 95, f"{name}: {e_metal} (base {e_base})"


def test_d600_metal_cap_95_not_reachable_above():
    """D-600: hard cap - a row with metal_share > 0 never reaches 96-100, even when the base
    score plus the full boost would exceed 95 (uptempo tekk base 83 + 15 = 98 -> 95)."""
    levels = _tekk_levels(210.0, 6, 3, 0.2, 0.55)
    blocks = _fixture_blocks(levels)
    flags = {i: ["metal_wall"] for i in blocks}
    e_base = wr.compute_track_metrics(blocks, bpm=210.0)["energy_score"]
    e_metal = wr.compute_track_metrics(blocks, bpm=210.0, feature_flags=flags)["energy_score"]
    assert e_base + wr.ENERGY_METAL_MAX_ADJUST > 95  # uncapped would exceed the cap
    assert e_metal == 95
    # a partial metal_share scales the boost but still respects the cap
    flags_half = {i: ["metal_wall"] for i in range(len(blocks) // 2)}
    e_half = wr.compute_track_metrics(blocks, bpm=210.0, feature_flags=flags_half)["energy_score"]
    assert e_half <= 95


def test_d600_boost_monotone_in_metal_share():
    """D-600: the metal boost is monotone non-decreasing in metal_share (more metal_wall
    blocks -> higher score); metal_share = 0 (flag data present, no metal) takes the
    D-571 tekk branch, not the metal branch."""
    levels = _metal_levels()
    blocks = _fixture_blocks(levels)
    n = len(blocks)
    e = []
    for k in (n // 4, n // 2, n):
        flags = {i: ["metal_wall"] for i in range(k)}
        e.append(wr.compute_track_metrics(blocks, bpm=None, feature_flags=flags)["energy_score"])
    assert all(b >= a for a, b in zip(e, e[1:])), e  # monotone rising with metal_share
    assert e[0] < e[-1]
    # flag data present but no metal_wall at all -> tekk branch (penalty), not metal boost
    e_no_metal = wr.compute_track_metrics(blocks, bpm=None, feature_flags={})["energy_score"]
    e_base = wr.compute_track_metrics(blocks, bpm=None)["energy_score"]
    assert e_no_metal < e_base
    assert e[0] > e_no_metal


def test_d600_altrow_without_flag_data_unchanged():
    """D-600: feature_flags=None (altrow, no flag data) leaves the energy score exactly
    unchanged - no metal boost without flag data."""
    blocks = _fixture_blocks(_metal_levels())
    e_none = wr.compute_track_metrics(blocks, bpm=None, feature_flags=None)["energy_score"]
    e_plain = wr.compute_track_metrics(blocks, bpm=None)["energy_score"]
    assert e_none == e_plain
    assert 70 <= e_none <= 85  # D-564 metal anchor unchanged for altrows


def test_d600_apply_metrics_passes_row_flags(db, event, song):
    """D-600: _apply_metrics feeds the parsed row.feature_flags into compute_track_metrics -
    a recording row with metal_wall flags on all blocks gets the boosted (capped) energy
    score; a NULL-flags row stays at the pure D-564 score."""
    levels = _metal_levels()[:100]
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks(levels))
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    e_altrow = row.energy_score  # feature_flags still NULL -> pure D-564
    db.commit()
    wr.merge_feature_flags(db, event.id, "trk-m", [[i, ["metal_wall"]] for i in range(100)])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    fixture = _fixture_blocks(_metal_levels()[:100])
    e_boosted = wr.compute_track_metrics(fixture, bpm=None, feature_flags={i: ["metal_wall"] for i in fixture})["energy_score"]
    assert e_boosted > e_altrow  # metal boost applied via the persisted flags
    assert e_boosted <= wr.ENERGY_METAL_CAP
    assert row.energy_score == e_boosted


def test_d571_boost_penalty_monotone_in_tekk_shares():
    """D-571: the adjustment is monotone in each tekk share (more share -> more boost) and
    monotone falling with their absence; metal_share > 0 wins over everything."""
    levels = _tekk_levels(160.0, 4, 2, 0.2, 0.55)
    blocks = _fixture_blocks(levels)
    n = len(blocks)
    e = []
    for k in (0, n // 4, n // 2, n):  # zaag share 0, 0.25, 0.5, 1.0
        flags = {i: ["zaag"] for i in range(k)}
        e.append(wr.compute_track_metrics(blocks, bpm=160.0, feature_flags=flags)["energy_score"])
    assert all(b >= a for a, b in zip(e, e[1:])), e  # monotone rising with the share
    assert e[0] < e[-1]
    # mixed tekk flags (triplet + reverse) boost the same way
    flags_mix = {i: ["triplet_kick", "reverse_bass"] for i in blocks}
    e_mix = wr.compute_track_metrics(blocks, bpm=160.0, feature_flags=flags_mix)["energy_score"]
    assert e_mix == e[-1]  # same tekk_mean (=1.0) -> same boost
    # D-600: a metal_wall flag takes the metal branch (tiny boost, no tekk penalty) instead
    # of the D-571 exemption - with tekk_share 0 the penalty branch would score e[0] (~-10)
    flags_metal = {0: ["metal_wall"]}
    e_metal = wr.compute_track_metrics(blocks, bpm=160.0, feature_flags=flags_metal)["energy_score"]
    assert e_metal > e[0]  # metal branch wins over the tekk penalty
    assert e_metal <= wr.ENERGY_METAL_CAP


def test_d571_apply_metrics_uses_row_flags(db, event, song):
    """D-571: _apply_metrics feeds the parsed row.feature_flags into compute_track_metrics -
    a recording row with zaag flags on all blocks gets the boosted energy score; a row with
    NULL flags (altrow) is unchanged."""
    levels = _tekk_levels(160.0, 4, 2, 0.2, 0.55)[:100]
    wr.merge_samples(db, event.id, "trk-m", 10000, _blocks(levels))
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    row.bpm = 160.0
    e_altrow = row.energy_score  # feature_flags still NULL -> pure D-564
    db.commit()
    wr.merge_feature_flags(db, event.id, "trk-m", [[i, ["zaag"]] for i in range(100)])
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    fixture = _fixture_blocks(_tekk_levels(160.0, 4, 2, 0.2, 0.55)[:100])
    e_pure = wr.compute_track_metrics(fixture, bpm=160.0)["energy_score"]
    e_boosted = wr.compute_track_metrics(fixture, bpm=160.0, feature_flags={i: ["zaag"] for i in fixture})["energy_score"]
    assert e_boosted > e_pure  # boost applied via the persisted flags
    assert row.energy_score == e_boosted


def test_d573_sse_blocks_delta_carries_live_energy(db, event, song, monkeypatch):
    """D-573: the SSE "blocks" delta built by the heartbeat carries the live energy score
    recomputed after every merge_samples (D-549), so the frontend updates waveform_energy
    during the play without a reload; a louder second merge moves the delta value too."""
    from types import SimpleNamespace

    from app.models import PlaybackDevice
    from app.routes import device as device_routes
    from app.services import live as live_hub
    from app.services.playback import hash_token

    monkeypatch.setattr("app.routes.device.get_settings", lambda: SimpleNamespace(waveform_source="daemon"))
    device = PlaybackDevice(
        name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(datetime.now(timezone.utc)),
        spotify_process_status="running", last_report_json=None, restart_on_exit=1,
        listener_address="192.168.1.5:9753", created_at=to_iso(datetime.now(timezone.utc)),
    )
    db.add(device)
    db.commit()
    device_routes._wf_sessions.clear()
    events = []
    monkeypatch.setattr(live_hub, "publish", lambda e, d: events.append((e, d)))

    def beat(position_ms, samples):
        return {
            "spotify_process_status": "running",
            "playback": {"playing": True, "title": "Metrik", "artist": "Künstler", "position_ms": position_ms},
            "audio_devices": [{"id": "d1", "name": "Spk", "is_default": True}],
            "default_device": "d1",
            "waveform_samples": samples,
        }

    device_routes.heartbeat(beat(3000, _blocks([0.5] * 10)), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    assert row is not None and row.energy_score is not None
    blocks_events = [d for e, d in events if e == "blocks"]
    assert blocks_events, "D-573: SSE blocks delta must be published during the play"
    assert blocks_events[-1]["energy"] == row.energy_score, "delta energy == live row energy (D-549)"
    first_energy = blocks_events[-1]["energy"]
    # a louder second merge recomputes the live energy and the delta follows
    device_routes.heartbeat(beat(6000, _blocks([0.9] * 10, start=10)), db=db, x_device_token="tok")
    db.commit()
    row = wr.get_recording(db, event.id, "trk-m")
    blocks_events = [d for e, d in events if e == "blocks"]
    assert blocks_events[-1]["energy"] == row.energy_score
    assert blocks_events[-1]["energy"] > first_energy, "louder blocks -> higher live energy in the delta"
    device_routes._wf_sessions.clear()
