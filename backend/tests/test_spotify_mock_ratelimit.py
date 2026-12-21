"""WP-6 (D-084): behavior tests against the central httpx-level Spotify mock
(backend/tests/spotify_mock.py), including both 429 variants exactly per the
official docs (classic rate limit with Retry-After header and no reason field;
quota 429 with error.reason "QUOTA_EXCEEDED").

No real Spotify API call is ever made (S-03).
"""

import asyncio
import json
import os

# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-wp6-search.db"
import pathlib as _pl  # noqa: E402

for _suffix in ("", "-wal", "-shm"):
    _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-wp6-search.db{_suffix}").unlink(missing_ok=True)

from app.scheduler import jobs  # noqa: E402
from app.spotify.client import QuotaActiveError, QuotaExceededError, RateLimitedError  # noqa: E402
from app.spotify.quota import cooldowns  # noqa: E402
from tests.spotify_mock import SpotifyApiMock, playlist_item, track_payload  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_cooldowns():
    cooldowns.reset()
    yield
    cooldowns.reset()


@pytest.fixture()
def no_sleep(monkeypatch):
    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", _no_sleep)


def _items(*tids):
    return [playlist_item(t) for t in tids]


async def test_classic_429_retry_after_le_120_retries_exactly_once(no_sleep):
    mock = SpotifyApiMock(rate_limit_after_calls=1, retry_after_s=1)
    client = mock.make_client()
    await client.get_track("a" * 22, token="tok")  # call 1: ok
    result = await client.get_playlist("playlist123", token="tok")  # call 2: 429, call 3 (retry): ok
    assert result["snapshot_id"] == "snap-1"
    assert mock.call_count == 3
    assert mock.classic_429_count == 1
    assert mock.quota_429_count == 0


async def test_classic_429_retry_after_above_120_raises_without_retry(no_sleep):
    mock = SpotifyApiMock(rate_limit_after_calls=1, retry_after_s=200)
    client = mock.make_client()
    await client.get_track("a" * 22, token="tok")  # call 1: ok
    with pytest.raises(RateLimitedError) as exc_info:
        await client.get_playlist("playlist123", token="tok")  # call 2: 429 RA=200 -> no retry
    assert exc_info.value.retry_after == 200
    assert mock.call_count == 2
    assert mock.classic_429_count == 1


async def test_quota_exceeded_never_retried_cooldown_and_shortcircuit():
    mock = SpotifyApiMock(quota_after_calls=1, quota_retry_after_s=65000)
    client = mock.make_client()
    result = await client.search_tracks("q", 0, token="tok")  # call 1: ok
    assert result["tracks"]["total"] == 0
    with pytest.raises(QuotaExceededError) as exc_info:
        await client.search_tracks("q", 0, token="tok")  # call 2: quota 429, no retry
    assert exc_info.value.code == "quota_exceeded"
    assert mock.call_count == 2  # exactly one request for the quota error
    assert mock.quota_429_count == 1
    left = cooldowns.remaining("search")
    assert left is not None and 64000 < left <= 65000
    with pytest.raises(QuotaActiveError) as active_info:
        await client.search_tracks("q", 0, token="tok")  # no network call
    assert active_info.value.code == "quota_cooldown"
    assert mock.call_count == 2  # mock counter unchanged: short-circuited locally


def test_watchdog_tick_under_quota_warns_quota_cooldown(db, event):
    from app.models import AppSetting, SpotifyAccount
    from app.timeutil import to_iso

    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt",
                        expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),
                        authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    db.add(acc)
    db.commit()
    mock = SpotifyApiMock(playback_playing=True, quota_after_calls=0, quota_retry_after_s=65000)
    result = asyncio.run(jobs.watchdog_tick(db, mock.make_client(), now=datetime.now(timezone.utc)))
    codes = {w["code"] for w in result["warnings"]}
    assert "quota_cooldown" in codes
    stored = json.loads(db.get(AppSetting, "watchdog_last").value)
    warn = next(w for w in stored["warnings"] if w["code"] == "quota_cooldown")
    assert "player" in warn["message"] and "Min." in warn["message"]
    assert mock.call_count == 1  # only the player call; sync skipped (no admin account)


def test_search_endpoint_under_quota_returns_503():
    """GET /api/search under an active quota cooldown -> HTTP 503 code quota_cooldown."""
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.auth.passwords import hash_password
    from app.db import Base, get_db
    from app.main import create_app
    from app.models import Event, EventConfig, SpotifyAccount, User
    from app.routes import search as search_route
    from app.timeutil import to_iso

    # NOTE: no per-test unlink - an earlier test may already hold the global
    # engine on this path; deleting the file under it breaks init_db (WAL)
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-wp6-search.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = factory()
    from sqlalchemy import select as _select

    from tests.conftest import seed_roles

    if db.execute(_select(User)).first() is None:  # idempotent: file persists across runs
        seed_roles(db)
        now = datetime.now(timezone.utc)
        db.add(User(username="bob", role="user", password_hash=hash_password("bob-password-123"), login_disabled=0, created_at=to_iso(now)))
        db.add(SpotifyAccount(account="admin", access_token="tok", refresh_token="rt",
                             expires_at=to_iso(now + timedelta(hours=1)), authorized_at=to_iso(now), scopes="x"))
        e = Event(name="P", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=1)),
                  latest_add_time=None, active_playlist_id="pl1", status="active",
                  location_lat=52.5, location_lng=13.4, timezone="Europe/Berlin", created_at=to_iso(now))
        db.add(e)
        db.commit()
        db.add(EventConfig(event_id=e.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8,
                           bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0,
                           budget_reset_mode="additive", sunrise_source="sunrise"))
        db.commit()

    mock = SpotifyApiMock(quota_after_calls=0, quota_retry_after_s=65000)
    app = create_app()

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(search_route, "SpotifyClient", lambda: mock.make_client())
    try:
        with TestClient(app) as client:
            r = client.post("/api/auth/login", json={"username": "bob", "password": "bob-password-123"})
            assert r.status_code == 200, r.text
            r = client.get("/api/search?q=abc")
            assert r.status_code == 503
            body = r.json()
            assert body["error"]["code"] == "quota_cooldown"
            assert "Suche vorübergehend nicht verfügbar" in body["error"]["message"]
            assert mock.call_count == 1  # exactly one real call, then local cooldown
    finally:
        monkeypatch.undo()
        app.dependency_overrides.clear()
        db.close()


async def test_both_rate_limit_kinds_in_one_run(no_sleep):
    """Classic 429 (retryable) and quota 429 (cooldown) in the same test run,
    kept apart by the family cooldown and the retry logic."""
    mock = SpotifyApiMock(rate_limit_after_calls=2, retry_after_s=1, quota_after_calls=4, quota_retry_after_s=65000)
    client = mock.make_client()
    await client.get_track("a" * 22, token="tok")  # 1 ok
    await client.get_track("b" * 22, token="tok")  # 2 ok
    # 3: classic 429 (window 3 > 2) -> one retry -> 4 ok
    result = await client.get_track("c" * 22, token="tok")
    assert result["id"] == "c" * 22
    assert mock.classic_429_count == 1
    assert mock.call_count == 4
    # 5: quota 429 -> QuotaExceededError, cooldown for tracks family
    with pytest.raises(QuotaExceededError):
        await client.get_track("d" * 22, token="tok")
    assert mock.quota_429_count == 1
    assert mock.call_count == 5
    # 6: same family short-circuited locally, different family still works
    with pytest.raises(QuotaActiveError):
        await client.get_track("e" * 22, token="tok")
    assert mock.call_count == 5  # cooldown short-circuits without a mock call


# --- D-631: DELETE /v1/playlists/{id}/items speaks the "items" body format ---


async def test_remove_items_items_body_accepted_by_mock():
    """The central mock accepts the current items wire format and records the body."""
    mock = SpotifyApiMock()
    client = mock.make_client()
    resp = await client.remove_items("playlist123", ["spotify:track:t1", "spotify:track:t2"], "snap-1", token="tok")
    assert resp["snapshot_id"].startswith("snap-")
    delete_bodies = [b for c, b in zip(mock.calls, mock.bodies) if c.startswith("DELETE")]
    assert delete_bodies == [{"items": [{"uri": "spotify:track:t1"}, {"uri": "spotify:track:t2"}], "snapshot_id": "snap-1"}]


async def test_remove_items_legacy_bodies_rejected_like_spotify():
    """The legacy {"tracks": [{"uri": ...}]} body and a top-level "uris" array both
    get the real 400 "No uris provided" (D-631 wire format is {"items": [...]})."""
    import httpx

    from tests.spotify_mock import API_BASE

    mock = SpotifyApiMock()
    async with httpx.AsyncClient(transport=mock.transport) as http:
        for legacy_body in (
            {"tracks": [{"uri": "spotify:track:t1"}], "snapshot_id": "snap-1"},
            {"uris": ["spotify:track:t1"], "snapshot_id": "snap-1"},
        ):
            r = await http.request(
                "DELETE",
                f"{API_BASE}/playlists/playlist123/items",
                json=legacy_body,
            )
            assert r.status_code == 400
            assert r.json()["error"]["message"] == "No uris provided"
