"""Tests for the Spotify Web API client (ANF-153, ANF-155, ANF-156).

All HTTP traffic is intercepted with httpx.MockTransport - no real Spotify
API call is ever made.
"""

import json

import httpx
import pytest

from app.spotify.client import (
    ForbiddenError,
    InvalidGrantError,
    QuotaActiveError,
    QuotaExceededError,
    RateLimitedError,
    ServerError,
    SpotifyClient,
    SpotifyError,
)
from app.spotify.quota import QuotaCooldownStore, cooldowns, endpoint_family


@pytest.fixture(autouse=True)
def _reset_quota_cooldowns():
    """MOD-380: the process-wide cooldown store must not leak between tests."""
    cooldowns.reset()
    yield
    cooldowns.reset()


def make_client(handler) -> SpotifyClient:
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport)
    return SpotifyClient(http=http)


async def test_get_track_uses_whitelisted_endpoint():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"id": "abc", "name": "Song", "duration_ms": 123000})

    client = make_client(handler)
    result = await client.get_track("abc", token="tok")
    assert result["duration_ms"] == 123000
    assert seen["url"] == "https://api.spotify.com/v1/tracks/abc"
    assert seen["auth"] == "Bearer tok"


async def test_search_limit_capped_at_10():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"tracks": {"items": [], "total": 0}})

    client = make_client(handler)
    await client.search_tracks("test", offset=20, token="tok", limit=50)
    assert seen["params"]["limit"] == "10"
    assert seen["params"]["offset"] == "20"
    assert seen["params"]["type"] == "track"


async def test_429_retried_once_then_succeeds(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"ok": True})

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", no_sleep)
    client = make_client(handler)
    result = await client.get_track("abc", token="tok")
    assert result == {"ok": True}
    assert calls["n"] == 2


async def test_429_persistent_raises_rate_limited(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "1"})

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", no_sleep)
    client = make_client(handler)
    with pytest.raises(RateLimitedError):
        await client.get_track("abc", token="tok")


async def test_403_raises_forbidden():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"status": 403, "message": "Forbidden"}})

    client = make_client(handler)
    with pytest.raises(ForbiddenError):
        await client.get_track("abc", token="tok")


async def test_5xx_raises_server_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = make_client(handler)
    with pytest.raises(ServerError):
        await client.get_track("abc", token="tok")


async def test_remove_items_carries_uris_and_snapshot():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"snapshot_id": "snap-2"})

    client = make_client(handler)
    await client.remove_items("pl1", ["spotify:track:abc"], "snap-1", token="tok")
    assert seen["method"] == "DELETE"
    assert seen["url"] == "https://api.spotify.com/v1/playlists/pl1/items"
    # ANF-156/D-631: top-level "items" array of {"uri": ...} + snapshot_id (a top-level
    # "uris" array is rejected by Spotify with 400 "No uris provided")
    assert seen["body"]["items"] == [{"uri": "spotify:track:abc"}]
    assert "uris" not in seen["body"]
    assert seen["body"]["snapshot_id"] == "snap-1"


async def test_remove_items_omits_empty_snapshot():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"snapshot_id": "snap-3"})

    client = make_client(handler)
    await client.remove_items("pl1", ["spotify:track:abc"], "", token="tok")
    assert seen["body"] == {"items": [{"uri": "spotify:track:abc"}]}  # no empty snapshot_id key


async def test_add_items_appends_without_position_by_default():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"snapshot_id": "snap-3"})

    client = make_client(handler)
    await client.add_items("pl1", ["spotify:track:abc"], token="tok")
    assert "position" not in seen["body"]
    assert seen["body"]["uris"] == ["spotify:track:abc"]


async def test_reorder_uses_put_items():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"snapshot_id": "snap-4"})

    client = make_client(handler)
    await client.reorder_items("pl1", range_start=0, insert_before=3, token="tok", snapshot_id="snap-1")
    assert seen["method"] == "PUT"
    assert seen["body"] == {"range_start": 0, "insert_before": 3, "snapshot_id": "snap-1"}


async def test_volume_clamped_to_0_100():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(204)

    client = make_client(handler)
    await client.set_volume("tok", 250, device_id="dev1")
    assert seen["params"]["volume_percent"] == "100"
    assert seen["params"]["device_id"] == "dev1"


async def test_refresh_invalid_grant_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "expired"})

    client = make_client(handler)
    with pytest.raises(InvalidGrantError):
        await client.refresh_token("rt", client_id="cid", client_secret="sec")


async def test_exchange_code_posts_to_accounts():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = request.content.decode()
        return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt", "expires_in": 3600})

    client = make_client(handler)
    result = await client.exchange_code("code1", "http://127.0.0.1:8000/callback", "cid", "sec")
    assert result["access_token"] == "at"
    assert seen["url"] == "https://accounts.spotify.com/api/token"
    assert "grant_type=authorization_code" in seen["body"]


def test_client_never_uses_client_credentials():
    # ANF-154: no client_credentials grant anywhere in the spotify package
    import pathlib

    spotify_dir = pathlib.Path(__file__).resolve().parent.parent / "app" / "spotify"
    for path in spotify_dir.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "client_credentials" not in text, f"client_credentials found in {path}"


def test_only_whitelisted_endpoints_used():
    # ANF-155: code review criterion, enforced as a test over the client module
    import pathlib
    import re

    allowed = {
        "/tracks/{track_id}", "/search", "/me/playlists", "/playlists/{playlist_id}",
        "/playlists/{playlist_id}/items", "/me/player", "/me/player/currently-playing",
        "/me/player/play", "/me/player/pause", "/me/player/volume", "/me/player/next",
        "/me/player/shuffle", "/me/player/repeat",  # D-103, beyond ANF-155
        "/me",  # GET /v1/me for the authorized account identity (shown in AdminUI)
        "/audio-analysis/{track_id}",  # D-453: per-song waveform source
        "/audio-features/{track_id}",  # D-515: per-track key/mode (tonality)
    }
    path = pathlib.Path(__file__).resolve().parent.parent / "app" / "spotify" / "client.py"
    text = path.read_text(encoding="utf-8")
    called = set(re.findall(r'"(/[a-z0-9_/\{\}\-]+)"', text))
    called = {c for c in called if c.startswith("/") and not c.startswith("//")}
    forbidden = called - allowed - {"/api/token"}
    assert not forbidden, f"non-whitelisted endpoints: {forbidden}"


async def test_generic_4xx_raises_spotify_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"status": 404, "message": "not found"}})

    client = make_client(handler)
    with pytest.raises(SpotifyError):
        await client.get_track("missing", token="tok")


async def test_start_playback_uses_put_not_post():
    # Spotify play endpoint is PUT /v1/me/player/play; POST returns 405
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        return httpx.Response(204)

    client = make_client(handler)
    await client.start_playback("tok", context_uri="spotify:playlist:pl1", device_id="dev1")
    assert seen["method"] == "PUT"
    assert seen["url"].startswith("https://api.spotify.com/v1/me/player/play")


async def test_2xx_with_empty_body_returns_none():
    # pause/next can return 200 with an empty body (not 204) - must not raise
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"")

    client = make_client(handler)
    assert await client.pause_playback("tok") is None
    assert await client.next_track("tok") is None


async def test_429_huge_retry_after_raises_without_sleeping(monkeypatch):
    # Retry-After of hours must not block a scheduler job: raise immediately
    calls = {"n": 0}
    slept = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "41066"})

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", fake_sleep)
    client = make_client(handler)
    with pytest.raises(RateLimitedError):
        await client.get_playlist_items("pl", "tok")
    assert calls["n"] == 1
    assert slept == []


async def test_429_retry_path_logs_method_path_retry_after_and_reason(monkeypatch, caplog):
    """MOD-358: the retry path must log method, path, Retry-After and the body reason."""
    import logging

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "2"},
                json={"error": {"status": 429, "message": "API rate limit exceeded", "reason": "rate_limited"}},
            )
        return httpx.Response(200, json={"ok": True})

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", no_sleep)
    client = make_client(handler)
    with caplog.at_level(logging.WARNING, logger="app.spotify.client"):
        result = await client.get_track("abc", token="tok")
    assert result == {"ok": True}
    msgs = [r.getMessage() for r in caplog.records if "429" in r.getMessage()]
    assert msgs, "429 retry path must be logged"
    assert any("GET" in m and "/tracks/abc" in m and "2.0" in m and "API rate limit exceeded" in m for m in msgs), msgs


async def test_429_raise_path_logs_method_path_retry_after_and_reason(monkeypatch, caplog):
    """MOD-358: the RateLimitedError raise path must be logged as well."""
    import logging

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "30"},
            json={"error": {"status": 429, "message": "quota exceeded for today"}},
        )

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", no_sleep)
    client = make_client(handler)
    with caplog.at_level(logging.WARNING, logger="app.spotify.client"):
        with pytest.raises(RateLimitedError):
            await client.get_playlist_items("pl", "tok")
    msgs = [r.getMessage() for r in caplog.records if "429" in r.getMessage()]
    assert msgs, "429 raise path must be logged"
    assert any("GET" in m and "/playlists/pl/items" in m and "30.0" in m and "quota exceeded for today" in m for m in msgs), msgs


async def test_429_log_without_body_reason_still_logs(monkeypatch, caplog):
    """MOD-358: a 429 without a JSON body must still log method/path/Retry-After."""
    import logging

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "7"}, content=b"too many requests")

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", no_sleep)
    client = make_client(handler)
    with caplog.at_level(logging.WARNING, logger="app.spotify.client"):
        with pytest.raises(RateLimitedError):
            await client.get_track("abc", token="tok")
    msgs = [r.getMessage() for r in caplog.records if "429" in r.getMessage()]
    assert msgs and any("/tracks/abc" in m and "7.0" in m and "too many requests" in m for m in msgs), msgs


# --- MOD-380/D-075: QUOTA_EXCEEDED detection with local cooldown ---


def test_endpoint_family_mapping():
    assert endpoint_family("/search") == "search"
    assert endpoint_family("/playlists/abc") == "playlists"
    assert endpoint_family("/playlists/abc/items") == "playlists"
    assert endpoint_family("/me/playlists") == "playlists"
    assert endpoint_family("/me/player") == "player"
    assert endpoint_family("/me/player/currently-playing") == "player"
    assert endpoint_family("/tracks/abc") == "tracks"
    assert endpoint_family("/me") == "me"
    assert endpoint_family("/something/else") == "other"


def test_cooldown_store_mark_and_remaining():
    store = QuotaCooldownStore()
    assert store.remaining("search", now=1000.0) is None
    store.mark("search", 600, now=1000.0)
    assert store.remaining("search", now=1000.0) == 600
    assert store.remaining("search", now=1599.0) == 1
    assert store.remaining("search", now=1600.0) is None  # expired
    assert store.remaining("player", now=1000.0) is None  # other families unaffected


async def test_429_quota_exceeded_single_request_no_retry_and_cooldown(monkeypatch):
    """MOD-380 (a): 429 with reason QUOTA_EXCEEDED + Retry-After 3600 -> exactly one
    request (no retry), QuotaExceededError, cooldown active for 3600 s."""
    calls = {"n": 0}
    slept = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "3600"},
            json={"error": {"status": 429, "message": "Quota exceeded", "reason": "QUOTA_EXCEEDED"}},
        )

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", fake_sleep)
    client = make_client(handler)
    with pytest.raises(QuotaExceededError) as exc_info:
        await client.search_tracks("abc", 0, token="tok")
    assert calls["n"] == 1
    assert slept == []  # never retried, never slept
    exc = exc_info.value
    assert isinstance(exc, SpotifyError)
    assert exc.code == "quota_exceeded"
    assert exc.family == "search"
    assert exc.retry_after == 3600
    left = cooldowns.remaining("search")
    assert left is not None and 3590 < left <= 3600


async def test_429_quota_exceeded_without_retry_after_uses_fallback_cooldown():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"status": 429, "message": "Quota exceeded", "reason": "QUOTA_EXCEEDED"}})

    client = make_client(handler)
    with pytest.raises(QuotaExceededError):
        await client.search_tracks("abc", 0, token="tok")
    left = cooldowns.remaining("search")
    assert left is not None and 290 < left <= 300  # defensive 300 s fallback


async def test_active_cooldown_short_circuits_without_network_call():
    """MOD-380 (b): a second call in the same family during the cooldown raises
    QuotaActiveError and the request counter stays unchanged (no network call)."""
    cooldowns.mark("search", 600)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"ok": True})

    client = make_client(handler)
    with pytest.raises(QuotaActiveError) as exc_info:
        await client.search_tracks("abc", 0, token="tok")
    assert calls["n"] == 0
    exc = exc_info.value
    assert exc.code == "quota_cooldown"
    assert exc.family == "search"
    assert 0 < exc.remaining <= 600


async def test_other_family_passes_during_cooldown():
    """MOD-380 (c): a call to a different family during the cooldown goes out normally."""
    cooldowns.mark("search", 600)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"id": "abc"})

    client = make_client(handler)
    result = await client.get_track("abc", token="tok")  # tracks family, not search
    assert result == {"id": "abc"}
    assert calls["n"] == 1


async def test_cooldown_expiry_allows_requests_again():
    store = cooldowns
    store.mark("search", 10, now=1000.0)
    assert store.remaining("search", now=1005.0) == 5
    assert store.remaining("search", now=1011.0) is None
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"ok": True})

    client = make_client(handler)
    store.mark("search", 10, now=1000.0)
    # simulate time passing by monkeypatching time.time inside the store
    import app.spotify.quota as quota_mod

    orig = quota_mod.time.time
    quota_mod.time.time = lambda: 2000.0
    try:
        result = await client.search_tracks("abc", 0, token="tok")
    finally:
        quota_mod.time.time = orig
    assert result == {"ok": True}
    assert calls["n"] == 1


async def test_429_without_reason_keeps_one_retry_behavior(monkeypatch):
    """MOD-380 (d): 429 without a reason field keeps the existing one-retry behavior."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, json={"error": {"status": 429, "message": "API rate limit exceeded"}})
        return httpx.Response(200, json={"ok": True})

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", no_sleep)
    client = make_client(handler)
    result = await client.search_tracks("abc", 0, token="tok")
    assert result == {"ok": True}
    assert calls["n"] == 2
    assert cooldowns.remaining("search") is None  # no cooldown recorded for plain rate limits


# --- D-450: quota cooldowns survive a container restart ---


def test_d450_cooldown_persists_across_restart(tmp_path, monkeypatch):
    """mark() writes the cooldown row into the app DB; a fresh store + load_persisted()
    (simulated restart) restores it, expired rows are removed, remaining is unchanged."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.models  # noqa: F401  (register all models)
    import app.spotify.quota as quota
    from app.db import Base
    from app.models import QuotaCooldown

    engine = create_engine(f"sqlite:///{tmp_path}/quota.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(quota, "_session_factory", factory)

    quota.cooldowns.reset()
    quota.cooldowns.mark("search", 3600, now=1000.0)
    s = factory()
    row = s.get(QuotaCooldown, "search")
    assert row is not None and row.expires_at == 1000.0 + 3600
    s.close()

    # simulated restart: new in-memory store + load from the DB
    fresh = QuotaCooldownStore()
    loaded = quota.load_persisted(store=fresh, now=1001.0)
    assert loaded == 1
    assert fresh.remaining("search", now=1001.0) == 3599
    assert fresh.remaining("player", now=1001.0) is None

    # expired rows are removed on load
    s = factory()
    s.add(QuotaCooldown(family="old", expires_at=5.0))
    s.commit()
    s.close()
    quota.load_persisted(store=fresh, now=1001.0)
    s = factory()
    assert s.get(QuotaCooldown, "old") is None
    s.close()
    quota.cooldowns.reset()


async def test_d450_client_raises_quota_active_without_network_after_restart(tmp_path, monkeypatch):
    """D-450: after a restart (memory wiped, reloaded from DB) the client raises
    QuotaActiveError for the cooled-down family without any network call."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.models  # noqa: F401
    import app.spotify.quota as quota
    from app.db import Base
    from app.spotify.client import QuotaActiveError, SpotifyClient

    engine = create_engine(f"sqlite:///{tmp_path}/quota2.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(quota, "_session_factory", factory)

    quota.cooldowns.reset()
    quota.cooldowns.mark("tracks", 600)  # real epoch: the client checks with the real clock
    # restart: wipe the in-memory store, reload from the persisted rows
    quota.cooldowns.reset()
    assert quota.cooldowns.remaining("tracks") is None
    quota.load_persisted(store=quota.cooldowns)
    left = quota.cooldowns.remaining("tracks")
    assert left is not None and 0 < left <= 600

    def boom(request):
        raise AssertionError("network call must not happen during an active cooldown")

    client = SpotifyClient(http=httpx.MockTransport(boom))
    with pytest.raises(QuotaActiveError):
        await client.get_track("abc", "tok")
    quota.cooldowns.reset()
