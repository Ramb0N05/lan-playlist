"""E2 tests: daemon-confirmed play seconds - a play is full when confirmed
seconds / song duration >= threshold (boundary inclusive), partial with >= 1
confirmed second below the threshold, unrated with 0 confirmed seconds.
Only daemon reports confirm seconds; charts expose plays_per_song (full only)
and partial_plays_per_song."""

import os

# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")
import pathlib as _pl
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-playconfirm.db"
for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-playconfirm.db{_suffix}")
    if _p.exists():
        _p.unlink()

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import PlaybackDevice, PlayConfirmedSecond, PlayHistory, Song, User  # noqa: E402
from app.routes.public import public_stats_charts  # noqa: E402
from app.scheduler.jobs import play_confirmation, record_daemon_play_seconds, record_play_observation  # noqa: E402
from app.services.playback import hash_token  # noqa: E402
from app.timeutil import to_iso  # noqa: E402
from tests.conftest import seed_roles  # noqa: E402


@pytest.fixture()
def db():
    for suffix in ("", "-wal", "-shm"):
        p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-playconfirm-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-playconfirm-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(PlaybackDevice(name="PC", device_token_hash=hash_token("tok"), restart_on_exit=1, created_at=to_iso(now)))
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def client(db):
    app = create_app()

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _song(db, event, tid, position, duration_ms=100_000):
    s = Song(event_id=event.id, spotify_track_id=tid, title=f"Song {tid}", artist="A",
             duration_ms=duration_ms, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
             position_in_playlist=position)
    db.add(s)
    db.commit()
    return s


def _confirm(db, ph, seconds):
    for s in range(seconds):
        db.add(PlayConfirmedSecond(play_history_id=ph.id, second=s))
    db.commit()


# --- boundary semantics (threshold 0.98, song duration 100 s -> 98 s full) ---


def test_exactly_at_threshold_is_full(db, event):
    s = _song(db, event, "tA", 1, duration_ms=100_000)
    ph = record_play_observation(db, event.id, "tA", observed_via="daemon")
    db.commit()
    _confirm(db, ph, 98)  # 98/100 = 0.98 exactly at the boundary
    confirmed, is_full, is_partial = play_confirmation(db, ph.id, s.duration_ms)
    assert confirmed == 98 and is_full and not is_partial


def test_one_second_below_threshold_is_partial(db, event):
    s = _song(db, event, "tB", 1, duration_ms=100_000)
    ph = record_play_observation(db, event.id, "tB", observed_via="daemon")
    db.commit()
    _confirm(db, ph, 97)  # 97/100 = 0.97 < 0.98
    confirmed, is_full, is_partial = play_confirmation(db, ph.id, s.duration_ms)
    assert confirmed == 97 and not is_full and is_partial


def test_zero_confirmed_seconds_is_unrated(db, event):
    s = _song(db, event, "tC", 1, duration_ms=100_000)
    ph = record_play_observation(db, event.id, "tC", observed_via="web_api")  # web_api never confirms
    db.commit()
    confirmed, is_full, is_partial = play_confirmation(db, ph.id, s.duration_ms)
    assert confirmed == 0 and not is_full and not is_partial


def test_threshold_is_configurable(db, event, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "play_confirmed_ratio_threshold", 0.5)
    s = _song(db, event, "tD", 1, duration_ms=100_000)
    ph = record_play_observation(db, event.id, "tD", observed_via="daemon")
    db.commit()
    _confirm(db, ph, 50)  # 50/100 = 0.5 >= 0.5 -> full with the configured threshold
    _, is_full, _ = play_confirmation(db, ph.id, s.duration_ms)
    assert is_full


# --- second crediting from consecutive daemon reports ---


def test_record_daemon_play_seconds_credits_covered_seconds(db, event):
    _song(db, event, "tE", 1, duration_ms=100_000)
    ph = record_play_observation(db, event.id, "tE", observed_via="daemon")
    db.commit()
    # 1 s heartbeat cadence: each report covers exactly one song second
    assert record_daemon_play_seconds(db, event.id, "tE", 0, 999) == 0  # 0 < s*1000 <= 999 -> none
    assert record_daemon_play_seconds(db, event.id, "tE", 999, 1999) == 1  # second 1
    assert record_daemon_play_seconds(db, event.id, "tE", 1999, 4999) == 3  # seconds 2,3,4 (coarser interval)
    assert record_daemon_play_seconds(db, event.id, "tE", 4999, 4999) == 0  # no progress -> nothing
    db.commit()
    _, is_full, is_partial = play_confirmation(db, ph.id, 100_000)
    assert not is_full and is_partial  # 4 of 100 s song: partial


def test_record_daemon_play_seconds_dedup(db, event):
    _song(db, event, "tF", 1)
    record_play_observation(db, event.id, "tF", observed_via="daemon")
    db.commit()
    assert record_daemon_play_seconds(db, event.id, "tF", 0, 5000) == 5
    db.commit()
    assert record_daemon_play_seconds(db, event.id, "tF", 0, 5000) == 0  # resend: already confirmed
    db.commit()


# --- heartbeat integration: only daemon reports confirm seconds ---


def _beat(position_ms, title="Song tG", artist="A", playing=True, seq=1):
    return {
        "spotify_process_status": "running",
        "playback": {"playing": playing, "title": title, "artist": artist, "position_ms": position_ms},
        "audio_devices": [{"id": "d1", "name": "Speaker", "is_default": True}],
        "log": [{"seq": seq, "boot_id": "b1", "ts": to_iso(datetime.now(timezone.utc)), "level": "INFO", "logger": "daemon", "message": f"beat {seq}"}],
    }


def test_heartbeat_confirms_seconds_and_charts_split_full_partial(client, db, event):
    _song(db, event, "tG", 1, duration_ms=100_000)  # 100 s song
    _song(db, event, "tH", 2, duration_ms=10_000)  # 10 s song
    client.post("/api/device/heartbeat", json=_beat(5_000, title="Song tG"), headers={"X-Device-Token": "tok"})  # song change -> row + seconds 1..5
    client.post("/api/device/heartbeat", json=_beat(60_000, title="Song tG", seq=2), headers={"X-Device-Token": "tok"})  # seconds 6..60
    client.post("/api/device/heartbeat", json=_beat(99_500, title="Song tG", seq=3), headers={"X-Device-Token": "tok"})  # seconds 61..99 -> 99/100 = 0.99 full
    client.post("/api/device/heartbeat", json=_beat(5_000, title="Song tH", seq=4), headers={"X-Device-Token": "tok"})  # tH: seconds 1..5 -> 5/10 = 0.5 partial
    charts = public_stats_charts(db)
    plays = {p["title"]: p["plays"] for p in charts["plays_per_song"]}
    partials = {p["title"]: p["plays"] for p in charts["partial_plays_per_song"]}
    assert plays == {"Song tG": 1, "Song tH": 0}, plays  # only the full play counts
    assert partials == {"Song tG": 0, "Song tH": 1}, partials
    # every song is listed in both charts, value 0 included, with position labels
    assert [p["position"] for p in charts["plays_per_song"]] == [1, 2]
    assert [p["position"] for p in charts["partial_plays_per_song"]] == [2, 1]


def test_web_api_observation_never_confirms_seconds(client, db, event):
    _song(db, event, "tI", 1, duration_ms=100_000)
    ph = record_play_observation(db, event.id, "tI", observed_via="web_api")
    db.commit()
    assert record_daemon_play_seconds(db, event.id, "tI", 0, 0) == 0  # no PlayHistory seconds without daemon beats
    charts = public_stats_charts(db)
    assert all(p["plays"] == 0 for p in charts["plays_per_song"])
    assert all(p["plays"] == 0 for p in charts["partial_plays_per_song"])
    assert ph.observed_via == "web_api"
