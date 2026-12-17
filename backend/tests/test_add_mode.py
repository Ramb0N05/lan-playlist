"""D-558/D-559: configurable song-add position (EventConfig.add_mode) - the GET/PUT
config routes carry add_mode (audit config_change, 422 on an invalid value) and add_song
computes the insert position per the decision tree (standard/bleifuss/bossfight/
vorbeben/nachbeben/good_night/wake_up/unknown with end fallback), shifts the DB positions
and sets the sync-pending marker for the watchdog transfer.

All Spotify traffic is mocked (S-03).
"""

from __future__ import annotations

import json
import os

# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")
import pathlib as _pl
import sys
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-add-mode.db"
for _suffix in ("", "-wal", "-shm"):
    _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-add-mode.db{_suffix}").unlink(missing_ok=True)

from app.models import AppSetting, AuditLog, Event, EventConfig, PlayHistory, PlaybackDevice, Song, SongPlayCounter, TrackCache, TrackWaveformRecording  # noqa: E402
from app.services.playback import hash_token  # noqa: E402
from app.services.playlist import _get_sync_pending, add_song, song_played  # noqa: E402
from app.timeutil import to_iso  # noqa: E402
from tests.spotify_mock import SpotifyApiMock  # noqa: E402

import asyncio  # noqa: E402


def _song(db, event, tid, pos, title=None):
    s = Song(event_id=event.id, spotify_track_id=tid, title=title or f"Song {tid}", artist="A",
             duration_ms=1000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
             position_in_playlist=pos)
    db.add(s)
    db.commit()
    return s


def _cache(db, tid, title="Song"):
    row = db.get(TrackCache, tid)
    if row is None:
        db.add(TrackCache(spotify_track_id=tid, title=f"{title} {tid}", artist="A", duration_ms=1000,
                          fetched_at=to_iso(datetime.now(timezone.utc))))
        db.commit()


def _rec(db, event, tid, *, energy=None, intro=None, plays=1):
    row = db.get(TrackWaveformRecording, (event.id, tid))
    if row is None:
        row = TrackWaveformRecording(
            event_id=event.id, spotify_track_id=tid, seconds="{}", duration_ms=1000, status="complete",
            block_ms=100, recording_plays=plays, created_at=to_iso(datetime.now(timezone.utc)),
            updated_at=to_iso(datetime.now(timezone.utc)),
        )
        db.add(row)
    row.energy_score = energy
    row.intro_peak_db = intro
    db.commit()


def _play(db, event, song, partial=False):
    db.add(PlayHistory(event_id=event.id, song_id=song.id, spotify_track_id=song.spotify_track_id,
                      started_at=to_iso(datetime.now(timezone.utc)), observed_via="daemon"))
    c = db.get(SongPlayCounter, (event.id, song.spotify_track_id))
    if c is None:
        c = SongPlayCounter(event_id=event.id, spotify_track_id=song.spotify_track_id)
        db.add(c)
    if partial:
        c.partial_plays = (c.partial_plays or 0) + 1
    else:
        c.plays = (c.plays or 0) + 1
    db.commit()


def _playing_device(db, title="Song t2", artist="A", playing=True):
    now = datetime.now(timezone.utc)
    dev = PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(now),
                         spotify_process_status="running",
                         last_report_json=json.dumps({"playback": {"playing": playing, "title": title, "artist": artist, "position_ms": 100}}),
                         restart_on_exit=1, listener_address="10.0.0.1:9753", created_at=to_iso(now))
    db.add(dev)
    db.commit()


def _add(db, event, config, tid):
    _cache(db, tid)
    mock = SpotifyApiMock()
    song = asyncio.run(add_song(db, mock.make_client(), event, config, tid, "tok", user=None))
    db.commit()
    return song, mock


def _positions(db, event):
    rows = db.execute(select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist, Song.id)).scalars().all()
    return [(s.spotify_track_id, s.position_in_playlist) for s in rows]


# --- decision tree ---


def test_standard_appends_at_end(db, event):
    cfg = db.get(EventConfig, event.id)
    assert cfg.add_mode == "standard"  # migration/model default
    s1 = _song(db, event, "t1", 1)
    s2 = _song(db, event, "t2", 2)
    song, _ = _add(db, event, cfg, "t3")
    assert song.position_in_playlist == 3
    assert _get_sync_pending(db, event.id) is True  # D-559: watchdog transfers the order
    assert _positions(db, event) == [("t1", 1), ("t2", 2), ("t3", 3)]


def test_unknown_mode_falls_back_to_end(db, event):
    cfg = db.get(EventConfig, event.id)
    cfg.add_mode = "bogus"
    db.commit()
    _song(db, event, "t1", 1)
    song, _ = _add(db, event, cfg, "t2")
    assert song.position_in_playlist == 2


def test_bleifuss_inserts_after_current_song(db, event):
    cfg = db.get(EventConfig, event.id)
    cfg.add_mode = "bleifuss"
    db.commit()
    _song(db, event, "t1", 1)
    s2 = _song(db, event, "t2", 2, title="Läuft gerade")
    _song(db, event, "t3", 3)
    _playing_device(db, title="Läuft gerade")
    song, _ = _add(db, event, cfg, "t4")
    assert song.position_in_playlist == 3  # directly after the current song (position 2)
    assert _positions(db, event) == [("t1", 1), ("t2", 2), ("t4", 3), ("t3", 4)]


def test_bleifuss_position_1_when_nothing_playing(db, event):
    cfg = db.get(EventConfig, event.id)
    cfg.add_mode = "bleifuss"
    db.commit()
    _song(db, event, "t1", 1)
    _song(db, event, "t2", 2)
    song, _ = _add(db, event, cfg, "t3")
    assert song.position_in_playlist == 1
    assert _positions(db, event) == [("t3", 1), ("t1", 2), ("t2", 3)]


def test_bossfight_highest_intro_peak_goes_to_unplayed_front(db, event):
    cfg = db.get(EventConfig, event.id)
    cfg.add_mode = "bossfight"
    db.commit()
    s1 = _song(db, event, "t1", 1)
    _play(db, event, s1)  # played
    s2 = _song(db, event, "t2", 2)  # unplayed, intro -20
    s3 = _song(db, event, "t3", 3)  # unplayed, intro -10
    _rec(db, event, "t2", intro=-20.0)
    _rec(db, event, "t3", intro=-10.0)
    _rec(db, event, "t4", intro=-5.0)  # the NEW song: highest intro peak
    song, _ = _add(db, event, cfg, "t4")
    assert song.position_in_playlist == 2  # front of the unplayed block (t2 at 2, t3 at 3)
    assert _positions(db, event) == [("t1", 1), ("t4", 2), ("t2", 3), ("t3", 4)]


def test_bossfight_without_or_lower_intro_peak_appends(db, event):
    cfg = db.get(EventConfig, event.id)
    cfg.add_mode = "bossfight"
    db.commit()
    s1 = _song(db, event, "t1", 1)
    _play(db, event, s1)
    _song(db, event, "t2", 2)
    _rec(db, event, "t2", intro=-5.0)  # unplayed with high intro peak
    # new song WITHOUT recording -> no intro peak -> end (documented consequence)
    song, _ = _add(db, event, cfg, "t3")
    assert song.position_in_playlist == 3
    # new song with a LOWER intro peak than an unplayed song -> end as well
    _rec(db, event, "t4", intro=-30.0)
    song2, _ = _add(db, event, cfg, "t4")
    assert song2.position_in_playlist == 4


def _energy_setup(db, event, cfg):
    cfg.add_mode = "standard"  # set per test
    s1 = _song(db, event, "t1", 1)
    s2 = _song(db, event, "t2", 2)
    s3 = _song(db, event, "t3", 3)
    _rec(db, event, "t1", energy=10)
    _rec(db, event, "t2", energy=90)  # max
    _rec(db, event, "t3", energy=40)
    return s1, s2, s3


def test_vorbeben_and_nachbeben_around_max_energy(db, event):
    cfg = db.get(EventConfig, event.id)
    s1, s2, s3 = _energy_setup(db, event, cfg)
    cfg.add_mode = "vorbeben"
    db.commit()
    song, _ = _add(db, event, cfg, "t4")
    assert song.position_in_playlist == 2  # directly before the max-energy song (t2 at 2)
    assert _positions(db, event) == [("t1", 1), ("t4", 2), ("t2", 3), ("t3", 4)]
    # reset
    for i, s in enumerate(db.execute(select(Song).where(Song.event_id == event.id)).scalars().all(), start=1):
        s.position_in_playlist = i
    db.delete(db.execute(select(Song).where(Song.spotify_track_id == "t4")).scalar_one())
    db.commit()
    cfg.add_mode = "nachbeben"
    db.commit()
    song, _ = _add(db, event, cfg, "t4")
    assert song.position_in_playlist == 3  # directly after t2 (position 2)


def test_good_night_and_wake_up_around_min_energy(db, event):
    cfg = db.get(EventConfig, event.id)
    _energy_setup(db, event, cfg)  # min energy = t1 (10) at position 1
    cfg.add_mode = "good_night"
    db.commit()
    song, _ = _add(db, event, cfg, "t4")
    assert song.position_in_playlist == 1  # before the min-energy song (t1 at 1)
    db.delete(db.execute(select(Song).where(Song.spotify_track_id == "t4")).scalar_one())
    for i, s in enumerate(db.execute(select(Song).where(Song.event_id == event.id)).scalars().all(), start=1):
        s.position_in_playlist = i
    db.commit()
    cfg.add_mode = "wake_up"
    db.commit()
    song, _ = _add(db, event, cfg, "t4")
    assert song.position_in_playlist == 2  # after t1 (position 1)


def test_energy_modes_fallback_to_end_without_energy_data(db, event):
    cfg = db.get(EventConfig, event.id)
    _song(db, event, "t1", 1)
    _song(db, event, "t2", 2)
    for mode in ("vorbeben", "nachbeben", "good_night", "wake_up"):
        cfg.add_mode = mode
        db.commit()
        tid = f"x{mode}"
        song, _ = _add(db, event, cfg, tid)
        rows = db.execute(select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist)).scalars().all()
        assert song.position_in_playlist == len(rows)  # appended at the end


def test_energy_tie_picks_first_position(db, event):
    cfg = db.get(EventConfig, event.id)
    _song(db, event, "t1", 1)
    _song(db, event, "t2", 2)
    _song(db, event, "t3", 3)
    _rec(db, event, "t1", energy=50)
    _rec(db, event, "t2", energy=50)  # tie with t1 -> first position wins (t1 at 1)
    cfg.add_mode = "vorbeben"
    db.commit()
    song, _ = _add(db, event, cfg, "t4")
    assert song.position_in_playlist == 1  # before t1 (first of the tied max-energy songs)


# --- config routes ---


def test_config_routes_carry_add_mode(api_client_add_mode):
    c, api_db = api_client_add_mode
    _login(c)
    r = c.get("/api/admin/events")
    assert r.status_code == 200
    cfg = next(e for e in r.json()["events"] if e["status"] == "active")["config"]
    assert cfg["add_mode"] == "standard"
    event_id = next(e for e in r.json()["events"] if e["status"] == "active")["id"]
    r = c.put(f"/api/admin/events/{event_id}/config", json={"add_mode": "bossfight"})
    assert r.status_code == 200, r.text
    assert api_db.get(EventConfig, event_id).add_mode == "bossfight"
    r = c.get("/api/admin/events")
    cfg = next(e for e in r.json()["events"] if e["status"] == "active")["config"]
    assert cfg["add_mode"] == "bossfight"
    entries = api_db.execute(select(AuditLog).where(AuditLog.action == "config_change")).scalars().all()
    payload = json.loads(entries[-1].payload_json)
    assert payload["key"] == "add_mode" and payload["new_value"] == "bossfight"
    r = c.put(f"/api/admin/events/{event_id}/config", json={"add_mode": "bogus"})
    assert r.status_code == 422


from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine as _ce  # noqa: E402
from sqlalchemy.orm import sessionmaker as _sm  # noqa: E402

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Event as _Event, User as _User  # noqa: E402
from tests.conftest import seed_roles  # noqa: E402


@pytest.fixture()
def api_client_add_mode():
    for suffix in ("", "-wal", "-shm"):
        _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-add-mode-api.db{suffix}").unlink(missing_ok=True)
    engine = _ce(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-add-mode-api.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = _sm(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(_User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(_Event(name="LAN", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=1)),
                       status="active", active_playlist_id="playlist123", timezone="UTC", created_at=to_iso(now),
                       location_lat=52.5, location_lng=13.4))
    session.commit()
    session.add(EventConfig(event_id=1, budget_day1_min=10, budget_following_days_min=5, max_song_min=8,
                            bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0,
                            budget_reset_mode="additive", sunrise_source="sunrise"))
    session.commit()
    app = create_app()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c, session
    app.dependency_overrides.clear()


def _login(c):
    r = c.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200, r.text
