"""Monitoring status + device-token persistence tests (Spotify mocked/absent)."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = "sqlite:////tmp/lan-playlist-test-monitoring.db"

import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-monitoring.db{_suffix}")
    if _p.exists():
        _p.unlink()

from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import AppSetting, Event, PlaybackDevice, User  # noqa: E402
from app.services import playback as playback_svc  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


@pytest.fixture()
def mdb():
    for suffix in ("", "-wal", "-shm"):
        p = _pl.Path(f"/tmp/lan-playlist-test-monitoring-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine("sqlite:////tmp/lan-playlist-test-monitoring-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    from tests.conftest import seed_roles
    from app.auth.passwords import hash_password

    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(Event(
        name="LAN", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=1)),
        status="active", active_playlist_id="pl1", timezone="UTC", created_at=to_iso(now),
        location_lat=52.5, location_lng=13.4,
    ))
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def client(mdb):
    app = create_app()

    def override_get_db():
        yield mdb

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _login_admin(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200


def test_monitoring_status_no_longer_500_and_has_current_track(client, mdb):
    # watchdog reports a current track that is neither in Song nor in TrackCache
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "abc123", "progress_ms": 5000, "warnings": []})))
    mdb.commit()
    _login_admin(client)
    r = client.get("/api/admin/playback/status")
    assert r.status_code == 200
    body = r.json()
    assert body["current_track"]["id"] == "abc123"
    assert "title" in body["current_track"] and "artist" in body["current_track"]
    assert "server_time" in body


def test_public_status_matches_monitoring_current_track(client, mdb):
    from app.models import Song

    now = to_iso(datetime.now(timezone.utc))
    mdb.add(Song(event_id=1, spotify_track_id="abc123", title="Titel", artist="Künstler", duration_ms=1000, added_by_user_id=None, added_at=now, position_in_playlist=1))
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "abc123", "progress_ms": 42, "warnings": []})))
    mdb.commit()
    pub = client.get("/api/public/status").json()
    _login_admin(client)
    mon = client.get("/api/admin/playback/status").json()
    assert pub["current"]["title"] == "Titel" == mon["current_track"]["title"]
    assert pub["current"]["artist"] == "Künstler" == mon["current_track"]["artist"]
    assert pub["current"]["spotify_track_id"] == mon["current_track"]["id"] == "abc123"


def test_device_token_survives_runtime_clear(mdb):
    device = PlaybackDevice(name="PC", device_token_hash=playback_svc.hash_token("plain-token-123"), created_at=to_iso(datetime.now(timezone.utc)))
    mdb.add(device)
    mdb.commit()
    playback_svc.store_device_token(mdb, device.id, "plain-token-123")
    mdb.commit()
    # simulate container restart: runtime dict is empty, DB (volume) persists
    playback_svc._runtime_tokens.clear()
    assert playback_svc.get_runtime_token(mdb, device.id) == "plain-token-123"
    # wrong/missing rows yield nothing
    assert playback_svc.get_runtime_token(mdb, 999) is None
    # stored value is not plaintext
    row = mdb.get(AppSetting, f"device_token_enc_{device.id}")
    assert "plain-token-123" not in row.value
