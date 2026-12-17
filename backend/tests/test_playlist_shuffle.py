"""T5 (D-089, MOD-399): shuffle + auto-shuffle.

Covers: shuffle_playlist two-phase transfer with ceil(N/100) calls (N=50 -> exactly
one replace_items, no get_playlist; N=250 -> 1 replace + 2 add_items at position
100/200), the /api/admin/playlist/shuffle + /auto-shuffle endpoints, auto-shuffle
once per due reset day, and the partial-failure marker resumed by watchdog_tick.

All Spotify traffic goes through backend/tests/spotify_mock.py (httpx.MockTransport)
or small fakes - S-03: no real Spotify call.
"""

from __future__ import annotations

import asyncio
import json
import os
# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")

import random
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
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-shuffle.db"
import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-shuffle.db{_suffix}")
    if _p.exists():
        _p.unlink()

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import AppSetting, AuditLog, Event, EventConfig, Song, SpotifyAccount, SunriseTime, User  # noqa: E402
from app.scheduler import jobs  # noqa: E402
from app.services.playlist import _get_shuffle_marker, shuffle_playlist  # noqa: E402
from app.spotify.client import SpotifyError  # noqa: E402
from app.timeutil import to_iso  # noqa: E402
from tests.spotify_mock import SpotifyApiMock  # noqa: E402


def _add_songs(db, event, n: int, prefix: str = "trk") -> list[Song]:
    now = to_iso(datetime.now(timezone.utc))
    songs = []
    for i in range(1, n + 1):
        s = Song(event_id=event.id, spotify_track_id=f"{prefix}{i:03d}", title=f"Song {i}", artist="A",
                 duration_ms=1000, added_by_user_id=None, added_at=now, position_in_playlist=i)
        db.add(s)
        songs.append(s)
    db.commit()
    return songs


def _positions(db, event) -> list[str]:
    rows = db.execute(select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist)).scalars().all()
    return [s.spotify_track_id for s in rows]


def _seed_accounts(db):
    now = datetime.now(timezone.utc)
    db.add(SpotifyAccount(account="admin", access_token="tok", refresh_token="rt",
                          expires_at=to_iso(now + timedelta(hours=1)), authorized_at=to_iso(now), scopes="x"))
    db.add(SpotifyAccount(account="playback", access_token="tok", refresh_token="rt",
                          expires_at=to_iso(now + timedelta(hours=1)), authorized_at=to_iso(now), scopes="x"))
    db.commit()


def test_shuffle_n50_exactly_one_replace_no_get_playlist(db, event):
    """N <= 100 -> exactly one replace_items call with the full URI list, no get_playlist."""
    songs = _add_songs(db, event, 50)
    original = _positions(db, event)
    mock = SpotifyApiMock()
    client = mock.make_client()
    rng = random.Random(42)
    expected = [s.spotify_track_id for s in songs]
    rng.shuffle(expected)

    result = asyncio.run(shuffle_playlist(db, client, event, "tok", None, rng=random.Random(42)))

    assert result["ok"] is True and result["count"] == 50
    assert result["calls_used"] == 1 and result["transfer_completed"] is True
    puts = [i for i, c in enumerate(mock.calls) if c == "PUT /v1/playlists/playlist123/items"]
    assert len(puts) == 1
    body = mock.bodies[puts[0]]
    assert set(body.keys()) == {"uris"}  # replace mode, no range_start/snapshot_id
    assert body["uris"] == [f"spotify:track:{tid}" for tid in expected]
    assert not any(c.startswith("GET /v1/playlists/") for c in mock.calls), "shuffle must not call get_playlist"
    # DB order is the shuffled permutation, positions consecutive 1..50
    assert _positions(db, event) == expected
    assert expected != original  # deterministic rng actually shuffled
    positions = [s.position_in_playlist for s in db.execute(select(Song).where(Song.event_id == event.id)).scalars().all()]
    assert sorted(positions) == list(range(1, 51))
    # snapshot from the replace response stored + audit entry written
    snap = db.get(AppSetting, f"playlist_snapshot_id_{event.id}")
    assert snap is not None and snap.value == "snap-1"
    entries = db.execute(select(AuditLog).where(AuditLog.action == "playlist_shuffle")).scalars().all()
    assert len(entries) == 1
    payload = json.loads(entries[0].payload_json)
    assert payload["count"] == 50 and payload["calls_used"] == 1 and payload["transfer_completed"] is True
    assert _get_shuffle_marker(db, event.id) is None


def test_shuffle_n250_replace_plus_two_adds(db, event):
    """N > 100 -> 1 replace (first 100) + add_items at position 100 and 200; ceil(250/100)=3 calls."""
    songs = _add_songs(db, event, 250)
    mock = SpotifyApiMock()
    client = mock.make_client()
    rng = random.Random(7)
    expected = [s.spotify_track_id for s in songs]
    rng.shuffle(expected)

    result = asyncio.run(shuffle_playlist(db, client, event, "tok", None, rng=random.Random(7)))

    assert result["calls_used"] == 3 and result["transfer_completed"] is True
    puts = [i for i, c in enumerate(mock.calls) if c == "PUT /v1/playlists/playlist123/items"]
    posts = [i for i, c in enumerate(mock.calls) if c == "POST /v1/playlists/playlist123/items"]
    assert len(puts) == 1 and len(posts) == 2
    assert mock.bodies[puts[0]]["uris"] == [f"spotify:track:{t}" for t in expected[:100]]
    assert mock.bodies[posts[0]]["position"] == 100
    assert mock.bodies[posts[0]]["uris"] == [f"spotify:track:{t}" for t in expected[100:200]]
    assert mock.bodies[posts[1]]["position"] == 200
    assert mock.bodies[posts[1]]["uris"] == [f"spotify:track:{t}" for t in expected[200:250]]
    assert not any(c.startswith("GET /v1/playlists/") for c in mock.calls)
    assert _positions(db, event) == expected


class _FailingAddClient:
    """replace_items succeeds, the first add_items fails definitively (typed error)."""

    def __init__(self, inner):
        self._inner = inner
        self.add_calls = 0

    async def replace_items(self, playlist_id, uris, token):
        return await self._inner.replace_items(playlist_id, uris, token)

    async def add_items(self, playlist_id, uris, token, position=None):
        self.add_calls += 1
        raise SpotifyError("Spotify error 500: boom", status=500, code="server_error")


def test_partial_failure_sets_marker_and_watchdog_completes(db, event):
    """replace ok, add-chunk fails -> marker set, DB order stays shuffled; the next
    watchdog_tick transfers the remaining chunk, stores the final snapshot, audits."""
    songs = _add_songs(db, event, 150)
    rng = random.Random(3)
    expected = [s.spotify_track_id for s in songs]
    rng.shuffle(expected)
    _seed_accounts(db)

    mock = SpotifyApiMock()
    failing = _FailingAddClient(mock.make_client())
    result = asyncio.run(shuffle_playlist(db, failing, event, "tok", None, rng=random.Random(3)))

    assert result["transfer_completed"] is False and result["calls_used"] == 1  # only the replace went through
    marker = _get_shuffle_marker(db, event.id)
    assert marker is not None
    assert marker["uris"] == [f"spotify:track:{t}" for t in expected]
    assert marker["done_chunks"] == 1 and marker["total_chunks"] == 2
    assert _positions(db, event) == expected  # DB order stays the shuffled one

    # next watchdog tick finishes the transfer with a healthy client
    mock2 = SpotifyApiMock()
    result2 = asyncio.run(jobs.watchdog_tick(db, mock2.make_client(), now=datetime.now(timezone.utc)))
    assert _get_shuffle_marker(db, event.id) is None
    posts = [i for i, c in enumerate(mock2.calls) if c == "POST /v1/playlists/playlist123/items"]
    assert len(posts) == 1
    assert mock2.bodies[posts[0]]["position"] == 100
    assert mock2.bodies[posts[0]]["uris"] == [f"spotify:track:{t}" for t in expected[100:150]]
    snap = db.get(AppSetting, f"playlist_snapshot_id_{event.id}")
    assert snap is not None and snap.value == "snap-1"  # final snapshot stored
    entries = db.execute(select(AuditLog).where(AuditLog.action == "playlist_shuffle")).scalars().all()
    assert len(entries) == 1
    assert json.loads(entries[0].payload_json)["transfer_completed"] is True
    assert _positions(db, event) == expected  # still the shuffled order, nothing lost
    assert "watchdog_error" not in {w["code"] for w in result2["warnings"]}


# --- endpoint level ---


@pytest.fixture()
def api_db():
    for suffix in ("", "-wal", "-shm"):
        _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-shuffle-api.db{suffix}").unlink(missing_ok=True)
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-shuffle-api.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    from tests.conftest import seed_roles

    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(User(username="bob", role="user", password_hash=hash_password("bob-password-123"), login_disabled=0, created_at=to_iso(now)))
    event = Event(name="Party", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=2)),
                  latest_add_time=None, active_playlist_id="playlist123", status="active",
                  location_lat=52.5, location_lng=13.4, timezone="Europe/Berlin", created_at=to_iso(now))
    session.add(event)
    session.commit()
    session.add(EventConfig(event_id=event.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8,
                            bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0,
                            budget_reset_mode="additive", sunrise_source="sunrise"))
    _seed_accounts(session)
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def client(api_db, monkeypatch):
    mock = SpotifyApiMock()
    monkeypatch.setattr("app.routes.admin_playlist.SpotifyClient", lambda: mock.make_client())
    app = create_app()

    def override_get_db():
        yield api_db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c, mock, api_db
    app.dependency_overrides.clear()


def _login(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200, r.text


def test_shuffle_endpoint_and_call_count(client):
    c, mock, api_db = client
    event = api_db.execute(select(Event).where(Event.status == "active")).scalars().first()
    _add_songs(api_db, event, 30)
    _login(c)
    r = c.post("/api/admin/playlist/shuffle")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["count"] == 30 and body["calls_used"] == 1 and body["transfer_completed"] is True
    puts = [i for i, call in enumerate(mock.calls) if call == "PUT /v1/playlists/playlist123/items"]
    assert len(puts) == 1 and len(mock.bodies[puts[0]]["uris"]) == 30
    assert not any(call.startswith("GET /v1/playlists/") for call in mock.calls)


def test_shuffle_endpoint_requires_playlist_edit_permission(client):
    c, mock, api_db = client
    r = c.post("/api/auth/login", json={"username": "bob", "password": "bob-password-123"})
    assert r.status_code == 200
    r = c.post("/api/admin/playlist/shuffle")
    assert r.status_code == 403
    r = c.put("/api/admin/playlist/auto-shuffle", json={"enabled": True})
    assert r.status_code == 403


def test_auto_shuffle_toggle_persists_and_is_exposed_in_playlist_view(client):
    c, mock, api_db = client
    event = api_db.execute(select(Event).where(Event.status == "active")).scalars().first()
    _login(c)
    assert c.get("/api/admin/playlist").json()["auto_shuffle"] is False
    r = c.put("/api/admin/playlist/auto-shuffle", json={"enabled": True})
    assert r.status_code == 200 and r.json() == {"ok": True, "auto_shuffle": True}
    cfg = api_db.get(EventConfig, event.id)
    assert cfg.auto_shuffle == 1
    assert c.get("/api/admin/playlist").json()["auto_shuffle"] is True  # survives "reload" (fresh GET)
    entries = api_db.execute(select(AuditLog).where(AuditLog.action == "config_change")).scalars().all()
    assert any(json.loads(e.payload_json).get("key") == "auto_shuffle" for e in entries)
    r = c.put("/api/admin/playlist/auto-shuffle", json={"enabled": False})
    assert r.json()["auto_shuffle"] is False
    assert c.get("/api/admin/playlist").json()["auto_shuffle"] is False


def test_auto_shuffle_runs_once_per_due_reset_day(db, event, user):
    """apply_due_resets with auto_shuffle=1 shuffles exactly once for the applied day;
    with auto_shuffle=0 no shuffle happens."""
    from app.models import EventConfig, SunriseTime
    from app.services import budget

    cfg = db.get(EventConfig, event.id)
    cfg.auto_shuffle = 1
    budget.ensure_state(db, event, cfg, user.id, 1)
    songs = _add_songs(db, event, 10)
    _seed_accounts(db)
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.add(SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(past), source="sunrise"))
    db.commit()

    mock = SpotifyApiMock()
    applied = asyncio.run(jobs.apply_due_resets(db, mock.make_client(), now=datetime.now(timezone.utc)))
    assert applied == [2]
    puts = [i for i, call in enumerate(mock.calls) if call == "PUT /v1/playlists/playlist123/items"]
    assert len(puts) == 1, f"auto-shuffle must issue exactly one replace call, got {mock.calls}"
    assert len(mock.bodies[puts[0]]["uris"]) == 10
    entries = db.execute(select(AuditLog).where(AuditLog.action == "playlist_shuffle")).scalars().all()
    assert len(entries) == 1
    # second run without a new due day -> no further shuffle
    asyncio.run(jobs.apply_due_resets(db, mock.make_client(), now=datetime.now(timezone.utc)))
    puts = [i for i, call in enumerate(mock.calls) if call == "PUT /v1/playlists/playlist123/items"]
    assert len(puts) == 1


def test_no_auto_shuffle_when_disabled(db, event, user):
    from app.models import SunriseTime
    from app.services import budget

    cfg = db.get(EventConfig, event.id)
    assert cfg.auto_shuffle == 0
    budget.ensure_state(db, event, cfg, user.id, 1)
    _add_songs(db, event, 5)
    _seed_accounts(db)
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.add(SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(past), source="sunrise"))
    db.commit()
    mock = SpotifyApiMock()
    asyncio.run(jobs.apply_due_resets(db, mock.make_client(), now=datetime.now(timezone.utc)))
    assert not any("PUT /v1/playlists/playlist123/items" == call for call in mock.calls)
    assert db.execute(select(AuditLog).where(AuditLog.action == "playlist_shuffle")).scalars().all() == []
