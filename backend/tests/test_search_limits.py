"""WP-4 (D-082): per-user sliding-window search limit (429 search_rate_limited) and
global server-side cache for identical queries on GET /api/search.

Spotify is never called: the route's SpotifyClient is replaced by a fake (S-03).
"""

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
os.environ["DATABASE_URL"] = "sqlite:////tmp/lan-playlist-test-search-limits.db"
import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-search-limits.db{_suffix}")
    if _p.exists():
        _p.unlink()

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Event, EventConfig, SpotifyAccount, User  # noqa: E402
from app.routes import search as search_route  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


class FakeSearchClient:
    def __init__(self):
        self.search_calls = 0

    async def search_tracks(self, query, offset, token, limit=10):
        self.search_calls += 1
        return {"tracks": {"items": [{"id": "t1", "name": "Song", "artists": [{"name": "A"}],
                                       "duration_ms": 1000, "album": {"images": [{"url": "http://img"}]}}],
                            "total": 1, "limit": limit, "offset": offset}}


class FakeSettings:
    search_rate_limit_per_user_per_min = 15
    search_cache_ttl_sec = 60


@pytest.fixture()
def sdb():
    for suffix in ("", "-wal", "-shm"):
        p = _pl.Path(f"/tmp/lan-playlist-test-search-limits-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine("sqlite:////tmp/lan-playlist-test-search-limits-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    from tests.conftest import seed_roles

    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(User(username="bob", role="user", password_hash=hash_password("bob-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(User(username="alice", role="user", password_hash=hash_password("alice-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(SpotifyAccount(account="admin", access_token="tok", refresh_token="rt",
                               expires_at=to_iso(now + timedelta(hours=1)), authorized_at=to_iso(now), scopes="x"))
    event = Event(name="Party", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=2)),
                  latest_add_time=None, active_playlist_id="pl1", status="active",
                  location_lat=52.5, location_lng=13.4, timezone="Europe/Berlin", created_at=to_iso(now))
    session.add(event)
    session.commit()
    session.add(EventConfig(event_id=event.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8,
                            bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0,
                            budget_reset_mode="additive", sunrise_source="local"))
    session.commit()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def _clean_search_state(monkeypatch):
    search_route._reset_search_state()
    monkeypatch.setattr(search_route, "get_settings", lambda: FakeSettings())
    yield
    search_route._reset_search_state()


@pytest.fixture()
def sclient(sdb, monkeypatch):
    fake = FakeSearchClient()
    monkeypatch.setattr(search_route, "SpotifyClient", lambda: fake)
    app = create_app()

    def override_get_db():
        yield sdb

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c, fake
    app.dependency_overrides.clear()


def _login(client, username, password):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text


def test_16th_search_of_user_within_60s_returns_429(sclient):
    client, fake = sclient
    _login(client, "bob", "bob-password-123")
    for i in range(15):
        r = client.get(f"/api/search?q=rock{i}")  # distinct queries to avoid the cache
        assert r.status_code == 200, (i, r.status_code, r.text)
    r = client.get("/api/search?q=noch-eine")
    assert r.status_code == 429
    body = r.json()
    assert body["error"]["code"] == "search_rate_limited"
    assert "Zu viele Suchanfragen" in body["error"]["message"]
    assert "Sekunden" in body["error"]["message"]
    assert fake.search_calls == 15  # the limited request never reached the client


def test_identical_query_of_two_users_hits_server_cache(sclient):
    client, fake = sclient
    _login(client, "bob", "bob-password-123")
    r1 = client.get("/api/search?q=Hello")
    assert r1.status_code == 200 and fake.search_calls == 1
    # switch user session: alice searches the identical query (case/whitespace-insensitive)
    client.cookies.clear()
    _login(client, "alice", "alice-password-123")
    r2 = client.get("/api/search?q=  hello ")
    assert r2.status_code == 200
    assert r2.json() == r1.json()
    assert fake.search_calls == 1  # exactly one search_tracks call for both users


def test_cache_disabled_with_ttl_zero(sclient, monkeypatch):
    monkeypatch.setattr(search_route, "get_settings", lambda: type("S", (), {"search_rate_limit_per_user_per_min": 15, "search_cache_ttl_sec": 0})())
    client, fake = sclient
    _login(client, "bob", "bob-password-123")
    assert client.get("/api/search?q=same").status_code == 200
    assert client.get("/api/search?q=same").status_code == 200
    assert fake.search_calls == 2


def test_rate_limit_zero_disables_limit(sclient, monkeypatch):
    monkeypatch.setattr(search_route, "get_settings", lambda: type("S", (), {"search_rate_limit_per_user_per_min": 0, "search_cache_ttl_sec": 60})())
    client, fake = sclient
    _login(client, "bob", "bob-password-123")
    for i in range(20):
        r = client.get(f"/api/search?q=vie{i}")
        assert r.status_code == 200
    assert fake.search_calls == 20
