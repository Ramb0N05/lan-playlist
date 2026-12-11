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
    RateLimitedError,
    ServerError,
    SpotifyClient,
    SpotifyError,
)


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


async def test_remove_items_carries_uri_and_snapshot():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"snapshot_id": "snap-2"})

    client = make_client(handler)
    await client.remove_items("pl1", "spotify:track:abc", "snap-1", token="tok")
    assert seen["method"] == "DELETE"
    assert seen["url"] == "https://api.spotify.com/v1/playlists/pl1/items"
    # ANF-156: uri in tracks[], snapshot_id top-level (fixes Spotify 400 "No uris provided")
    assert seen["body"]["tracks"] == [{"uri": "spotify:track:abc"}]
    assert seen["body"]["snapshot_id"] == "snap-1"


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
        "/me",  # GET /v1/me for the authorized account identity (shown in AdminUI)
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
