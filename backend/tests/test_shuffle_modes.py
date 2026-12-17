"""D-551..D-557: shuffle modes (camelot, bpm_arc, energy, level_gate, moshpit, grumpy)
on top of the MOD-399/D-089 two-phase transfer: mode parameter on the route (422 on an
invalid value, default random), per-mode ordering properties, determinism with an injected
rng, the cold-start rule (never-played songs neutral + marked), and the audit payload.

All Spotify traffic goes through backend/tests/spotify_mock.py - S-03: no real Spotify call.
"""

from __future__ import annotations

import asyncio
import json
import random
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models import AuditLog, PlayHistory, Song, TrackWaveformRecording
from app.services import shuffle_modes as sm
from app.services.playlist import PlaylistError, shuffle_playlist
from app.services.waveform_recording import merge_samples
from app.timeutil import to_iso
from tests.spotify_mock import SpotifyApiMock


def _add_song(db, event, tid: str, position: int) -> Song:
    s = Song(event_id=event.id, spotify_track_id=tid, title=f"Song {tid}", artist="A",
             duration_ms=1000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
             position_in_playlist=position)
    db.add(s)
    db.commit()
    return s


def _seed_recording(db, event, tid: str, *, key=None, mode=None, bpm=None, energy=None, median=None, plays=1):
    """A finished recording row carrying the analysis/metric values (daemon mode source)."""
    row = TrackWaveformRecording(
        event_id=event.id, spotify_track_id=tid, seconds="{}", duration_ms=1000,
        status="complete", block_ms=100, recording_plays=plays, revalidation_pending=0,
        bpm=bpm, track_key=key, track_mode=mode,
        created_at=to_iso(datetime.now(timezone.utc)), updated_at=to_iso(datetime.now(timezone.utc)),
    )
    row.energy_score = energy
    row.median_dbfs = median
    db.add(row)
    db.commit()
    return row


def _mark_played(db, event, song):
    db.add(PlayHistory(event_id=event.id, song_id=song.id, spotify_track_id=song.spotify_track_id,
                      started_at=to_iso(datetime.now(timezone.utc)), observed_via="daemon"))
    db.commit()


def _positions(db, event) -> list[str]:
    rows = db.execute(select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist)).scalars().all()
    return [s.spotify_track_id for s in rows]


def _run_shuffle(db, event, mode, seed=42):
    mock = SpotifyApiMock()
    result = asyncio.run(shuffle_playlist(db, mock.make_client(), event, "tok", None, rng=random.Random(seed), mode=mode))
    return result, mock


# --- unit level: ordering properties ---


def test_camelot_chain_is_harmonically_compatible(db, event):
    # keys 8B/9B/8A (C-Dur, G-Dur, A-Moll): every pair is compatible (distance <= 1, the
    # relative pair 8B/8A shares the number), so the greedy chain has no fallback for any seed
    specs = [("t1", 0, 1), ("t2", 7, 1), ("t3", 9, 0)]
    songs = []
    for i, (tid, key, mode) in enumerate(specs, start=1):
        s = _add_song(db, event, tid, i)
        _seed_recording(db, event, tid, key=key, mode=mode, plays=1)
        _mark_played(db, event, s)
        songs.append(s)
    feats = sm.song_features(db, event.id, songs)
    for seed in range(10):
        order = sm.mode_camelot(songs, feats, random.Random(seed))
        assert sorted(s.spotify_track_id for s in order) == ["t1", "t2", "t3"]
        nums = [sm.camelot_number(feats[s.spotify_track_id]["key"], feats[s.spotify_track_id]["mode"]) for s in order]
        for a, b in zip(nums, nums[1:]):
            assert sm.camelot_distance(a, b) <= 1, f"incompatible neighbours {a},{b} in {nums} (seed {seed})"


def test_camelot_fallback_when_no_compatible_candidate(db, event):
    # mutually distant keys (1, 5, 9): no compatible candidate exists -> the rest follows
    # in random order; the result is still a full permutation
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 4)]
    for i, s in enumerate(songs):
        _seed_recording(db, event, s.spotify_track_id, key=[0, 4, 8][i], mode=1, plays=1)
        _mark_played(db, event, s)
    feats = sm.song_features(db, event.id, songs)
    order = sm.mode_camelot(songs, feats, random.Random(0))
    assert sorted(s.spotify_track_id for s in order) == ["t1", "t2", "t3"]


def test_camelot_deterministic_with_seeded_rng(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 9)]
    for i, s in enumerate(songs):
        _seed_recording(db, event, s.spotify_track_id, key=i % 12, mode=i % 2, plays=1)
        _mark_played(db, event, s)
    feats = sm.song_features(db, event.id, songs)
    a = [s.spotify_track_id for s in sm.mode_camelot(songs, feats, random.Random(7))]
    b = [s.spotify_track_id for s in sm.mode_camelot(songs, feats, random.Random(7))]
    assert a == b


def test_coldstart_songs_are_neutral_and_marked(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 5)]
    # t1..t3 played with keys, t4 never played (no recording, no play history)
    for i, s in enumerate(songs[:3]):
        _seed_recording(db, event, s.spotify_track_id, key=i, mode=1, plays=1)
        _mark_played(db, event, s)
    feats = sm.song_features(db, event.id, songs)
    assert feats["t4"]["coldstart"] is True
    assert all(feats[f"t{i}"]["coldstart"] is False for i in (1, 2, 3))
    # neutral: a keyless song never breaks compatibility
    assert sm.camelot_compatible(None, 5) and sm.camelot_compatible(5, None)
    result, _ = _run_shuffle(db, event, "camelot")
    assert result["coldstart"] == ["t4"]


def test_bpm_arc_windows(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 13)]
    bpms = [100, 140, 90, 150, 75, 120, 130, 80, 145, 95, 110, 135]
    for s, b in zip(songs, bpms):
        _seed_recording(db, event, s.spotify_track_id, bpm=b, plays=1)
        _mark_played(db, event, s)
    feats = sm.song_features(db, event.id, songs)
    order = sm.mode_bpm_arc(songs, feats, random.Random(5))
    assert len(order) == 12
    for w, start in enumerate(range(0, 12, sm.BPM_ARC_WINDOW)):
        window = order[start:start + sm.BPM_ARC_WINDOW]
        vals = [sm.norm_bpm(feats[s.spotify_track_id]["bpm"]) for s in window]
        valley = ((w + 1) % 4) == 0
        if valley:
            assert vals == sorted(vals, reverse=True), f"valley window {w} not descending: {vals}"
        else:
            assert vals == sorted(vals), f"ascending window {w} not ascending: {vals}"


def test_bpm_arc_half_double_time_is_octave_equivalent():
    assert sm.norm_bpm(75) == sm.norm_bpm(150) == pytest.approx(75.0)
    assert sm.bpm_octave_jump(75, 150) == pytest.approx(0.0)
    assert sm.bpm_octave_jump(None, 120) == 0.0


def test_energy_mode_minimizes_neighbour_differences(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 9)]
    energies = [10, 90, 20, 80, 30, 70, 40, 60]
    for s, e in zip(songs, energies):
        _seed_recording(db, event, s.spotify_track_id, energy=e, plays=1)
        _mark_played(db, event, s)
    feats = sm.song_features(db, event.id, songs)
    base = list(songs)
    random.Random(3).shuffle(base)
    before = sm._energy_objective(base, feats)
    order = sm.mode_energy(songs, feats, random.Random(3))
    after = sm._energy_objective(order, feats)
    assert after <= before
    # the optimal arrangement of these values alternates low/high -> much lower objective
    assert after < before * 0.6
    # deterministic with the same seed
    order2 = sm.mode_energy(songs, feats, random.Random(3))
    assert [s.spotify_track_id for s in order] == [s.spotify_track_id for s in order2]


def test_level_gate_no_violation_when_base_already_gated(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 5)]
    medians = [-30.0, -28.0, -26.0, -24.0]  # all adjacent gaps 2 dB < threshold
    for s, m in zip(songs, medians):
        _seed_recording(db, event, s.spotify_track_id, median=m, plays=1)
        _mark_played(db, event, s)
    feats = sm.song_features(db, event.id, songs)
    order = sm.mode_level_gate(songs, feats, random.Random(2))
    vals = [feats[s.spotify_track_id]["median_dbfs"] for s in order]
    assert sorted(vals) == vals or all(abs(a - b) <= sm.LEVEL_GATE_THRESHOLD_DB for a, b in zip(vals, vals[1:]))
    assert sorted(vals) == sorted(medians)  # still a permutation
    assert sm.LEVEL_GATE_THRESHOLD_DB == 6.0  # documented module constant in dB


def test_level_gate_deterministic_and_bounded(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 7)]
    medians = [-30.0, -5.0, -28.0, -6.0, -20.0, -12.0]
    for s, m in zip(songs, medians):
        _seed_recording(db, event, s.spotify_track_id, median=m, plays=1)
        _mark_played(db, event, s)
    feats = sm.song_features(db, event.id, songs)
    a = [s.spotify_track_id for s in sm.mode_level_gate(songs, feats, random.Random(4))]
    b = [s.spotify_track_id for s in sm.mode_level_gate(songs, feats, random.Random(4))]
    assert a == b  # deterministic for a given rng
    assert sorted(a) == sorted(s.spotify_track_id for s in songs)


def test_level_gate_missing_median_is_neutral(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 4)]
    _seed_recording(db, event, "t1", median=-30.0, plays=1)
    _mark_played(db, event, songs[0])
    _seed_recording(db, event, "t2", median=-5.0, plays=1)
    _mark_played(db, event, songs[1])
    # t3: no median at all (cold) -> must not crash and must not count as violation
    feats = sm.song_features(db, event.id, songs)
    order = sm.mode_level_gate(songs, feats, random.Random(1))
    assert len(order) == 3


# --- integration through shuffle_playlist: transfer + audit ---


def test_shuffle_playlist_mode_in_result_and_audit(db, event):
    _add_song(db, event, "t1", 1)
    _add_song(db, event, "t2", 2)
    result, mock = _run_shuffle(db, event, "camelot")
    assert result["mode"] == "camelot" and result["ok"] is True
    assert result["coldstart"] == ["t1", "t2"]  # never played -> neutral + marked
    entries = db.execute(select(AuditLog).where(AuditLog.action == "playlist_shuffle")).scalars().all()
    assert len(entries) == 1
    payload = json.loads(entries[0].payload_json)
    assert payload["mode"] == "camelot"
    assert payload["coldstart"] == ["t1", "t2"]


def test_shuffle_playlist_invalid_mode_422(db, event):
    _add_song(db, event, "t1", 1)
    with pytest.raises(PlaylistError) as exc:
        asyncio.run(shuffle_playlist(db, SpotifyApiMock().make_client(), event, "tok", None, mode="bogus"))
    assert exc.value.status == 422


def test_shuffle_playlist_default_mode_is_random_and_deterministic(db, event):
    for i in range(1, 11):
        _add_song(db, event, f"t{i:02d}", i)
    r1, _ = _run_shuffle(db, event, "random", seed=9)
    order1 = _positions(db, event)
    # reset positions and shuffle again with the same seed -> identical order
    for i, s in enumerate(db.execute(select(Song).where(Song.event_id == event.id)).scalars().all(), start=1):
        s.position_in_playlist = i
    db.commit()
    r2, _ = _run_shuffle(db, event, "random", seed=9)
    assert r1["mode"] == "random" and r2["mode"] == "random"
    assert order1 == _positions(db, event)


# --- fun modes (D-556/D-557) ---


def test_moshpit_maximizes_contrast(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 6)]
    # bpms spread wide, keys spread wide (camelot numbers 1, 4, 7, 10, 2)
    data = [(120.0, 0, 1), (150.0, 4, 1), (75.0, 7, 1), (100.0, 10, 1), (140.0, 2, 1)]
    for s, (bpm, key, mode) in zip(songs, data):
        _seed_recording(db, event, s.spotify_track_id, bpm=bpm, key=key, mode=mode, plays=1)
        _mark_played(db, event, s)
    feats = sm.song_features(db, event.id, songs)
    order = sm.mode_moshpit(songs, feats, random.Random(11))
    assert sorted(s.spotify_track_id for s in order) == [s.spotify_track_id for s in songs]
    # greedy property: every chosen successor maximizes bpm_jump + 10*camelot_distance
    # against the previous song among the remaining ones (verified by re-simulation)
    remaining = list(songs)
    random.Random(11).shuffle(remaining)
    sim = [remaining.pop(0)]
    while remaining:
        cur = sim[-1]
        cf = feats[cur.spotify_track_id]
        cur_num = sm.camelot_number(cf["key"], cf["mode"])

        def contrast(cand):
            f = feats[cand.spotify_track_id]
            num = sm.camelot_number(f["key"], f["mode"])
            dist = sm.camelot_distance(cur_num, num) if (cur_num is not None and num is not None) else 0
            return sm.bpm_octave_jump(cf["bpm"], f["bpm"]) + 10.0 * dist

        best = max(remaining, key=contrast)
        remaining.remove(best)
        sim.append(best)
    assert [s.spotify_track_id for s in order] == [s.spotify_track_id for s in sim]
    # and the contrast objective is high: 75 ~ 150 are octave-equal, so the max bpm jump
    # between 75/150 and the others is 25 (to 100) etc.
    jumps = []
    for a, b in zip(order, order[1:]):
        fa, fb = feats[a.spotify_track_id], feats[b.spotify_track_id]
        na = sm.camelot_number(fa["key"], fa["mode"])
        nb = sm.camelot_number(fb["key"], fb["mode"])
        jumps.append(sm.bpm_octave_jump(fa["bpm"], fb["bpm"]) + 10.0 * (sm.camelot_distance(na, nb) if na is not None and nb is not None else 0))
    assert sum(jumps) > 0


def test_grumpy_greedily_worst_and_audit_objective(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 6)]
    keys = [0, 4, 8, 1, 5]  # camelot majors: 8, 12, 2, 3, 12? -> distances computed via wheel
    for i, s in enumerate(songs):
        _seed_recording(db, event, s.spotify_track_id, key=keys[i], mode=1, plays=1)
        _mark_played(db, event, s)
    result, _ = _run_shuffle(db, event, "grumpy", seed=6)
    assert result["mode"] == "grumpy"
    assert "objective" in result and result["objective"] > 0
    entries = db.execute(select(AuditLog).where(AuditLog.action == "playlist_shuffle")).scalars().all()
    payload = json.loads(entries[-1].payload_json)
    assert payload["mode"] == "grumpy" and payload["objective"] == result["objective"]
    # proof of "worst sequence": the objective equals the sum of the camelot distances of
    # the resulting neighbour pairs (greedy maximum)
    feats = sm.song_features(db, event.id, db.execute(select(Song).where(Song.event_id == event.id)).scalars().all())
    order = _positions(db, event)
    total = 0
    for a, b in zip(order, order[1:]):
        na = sm.camelot_number(feats[a]["key"], feats[a]["mode"])
        nb = sm.camelot_number(feats[b]["key"], feats[b]["mode"])
        total += sm.camelot_distance(na, nb)
    assert total == result["objective"]


def test_moshpit_coldstart_neutral(db, event):
    songs = [_add_song(db, event, f"t{i}", i) for i in range(1, 4)]
    _seed_recording(db, event, "t1", bpm=100.0, key=0, mode=1, plays=1)
    _mark_played(db, event, songs[0])
    _seed_recording(db, event, "t2", bpm=150.0, key=7, mode=1, plays=1)
    _mark_played(db, event, songs[1])
    # t3 never played -> neutral (contrast 0), still part of the permutation
    result, _ = _run_shuffle(db, event, "moshpit", seed=3)
    assert result["coldstart"] == ["t3"]
    assert sorted(_positions(db, event)) == ["t1", "t2", "t3"]


# --- endpoint level (uses the api fixture pattern of test_playlist_shuffle.py) ---


def test_shuffle_endpoint_mode_param_and_422(api_client_shuffle):
    c, mock, api_db = api_client_shuffle
    from app.models import Event, EventConfig

    event = api_db.execute(select(Event).where(Event.status == "active")).scalars().first()
    for i in range(1, 6):
        api_db.add(Song(event_id=event.id, spotify_track_id=f"m{i}", title=f"M{i}", artist="A",
                        duration_ms=1000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                        position_in_playlist=i))
    api_db.commit()
    _login(c)
    r = c.post("/api/admin/playlist/shuffle", json={"mode": "bogus"})
    assert r.status_code == 422, f"invalid mode must be 422: {r.status_code} {r.text}"
    r = c.post("/api/admin/playlist/shuffle", json={"mode": "energy"})
    assert r.status_code == 200 and r.json()["mode"] == "energy"
    r = c.post("/api/admin/playlist/shuffle")  # no body -> random, backwards compatible
    assert r.status_code == 200 and r.json()["mode"] == "random"
    entries = api_db.execute(select(AuditLog).where(AuditLog.action == "playlist_shuffle")).scalars().all()
    modes = [json.loads(e.payload_json)["mode"] for e in entries]
    assert modes == ["energy", "random"]


import os
# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")

import pathlib as _pl
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-shuffle-modes.db"
for _suffix in ("", "-wal", "-shm"):
    _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-shuffle-modes.db{_suffix}").unlink(missing_ok=True)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine as _ce  # noqa: E402
from sqlalchemy.orm import sessionmaker as _sm  # noqa: E402

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Event as _Event, SpotifyAccount as _Acc, User as _User  # noqa: E402
from tests.conftest import seed_roles  # noqa: E402


@pytest.fixture()
def api_client_shuffle():
    for suffix in ("", "-wal", "-shm"):
        _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-shuffle-modes-api.db{suffix}").unlink(missing_ok=True)
    engine = _ce(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-shuffle-modes-api.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = _sm(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(_User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(_Event(name="LAN", start_ts=to_iso(now - __import__("datetime").timedelta(hours=1)), end_ts=to_iso(now + __import__("datetime").timedelta(days=1)),
                       status="active", active_playlist_id="playlist123", timezone="UTC", created_at=to_iso(now),
                       location_lat=52.5, location_lng=13.4))
    session.commit()
    session.add(_Acc(account="admin", access_token="tok", refresh_token="rt", expires_at=to_iso(now + __import__("datetime").timedelta(hours=1)), authorized_at=to_iso(now), scopes="x"))
    session.add(_Acc(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(now + __import__("datetime").timedelta(hours=1)), authorized_at=to_iso(now), scopes="x"))
    session.commit()
    mock = SpotifyApiMock()
    import app.routes.admin_playlist as ap

    orig = ap.SpotifyClient
    ap.SpotifyClient = lambda: mock.make_client()
    app = create_app()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c, mock, session
    app.dependency_overrides.clear()
    ap.SpotifyClient = orig


def _login(c):
    r = c.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200, r.text
