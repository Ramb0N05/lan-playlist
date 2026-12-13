"""WP-3 (D-081): per-family rate guard (sliding 60 s window) in throttle.py and
its anchoring in SpotifyClient._request (ThrottleActiveError, code "local_throttle").

All HTTP traffic is intercepted with httpx.MockTransport - no real Spotify API
call is ever made.
"""

import httpx
import pytest

from app.spotify import throttle
from app.spotify.client import SpotifyClient, ThrottleActiveError
from app.spotify.quota import cooldowns
from app.spotify.throttle import FamilyRateLimiter, family_limiter, parse_family_rate_limits


@pytest.fixture(autouse=True)
def _reset_stores():
    cooldowns.reset()
    family_limiter.reset()
    yield
    cooldowns.reset()
    family_limiter.reset()


def _settings(monkeypatch, spec):
    class FakeSettings:
        family_rate_limits_per_min = spec

    monkeypatch.setattr(throttle.config, "get_settings", lambda: FakeSettings())


def make_client(handler) -> SpotifyClient:
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport)
    return SpotifyClient(http=http)


def ok_handler(counter):
    def handler(request: httpx.Request) -> httpx.Response:
        counter["n"] += 1
        return httpx.Response(200, json={"snapshot_id": "s", "ok": True})

    return handler


# --- parsing ---


def test_parse_family_rate_limits_valid_and_invalid():
    limits = parse_family_rate_limits("playlists=10, search=3,,bogus,tracks=abc,=5")
    assert limits == {"playlists": 10, "search": 3}  # invalid pairs ignored
    assert parse_family_rate_limits("") == {}
    assert parse_family_rate_limits(None) == {}


def test_limiter_window_logic():
    limiter = FamilyRateLimiter()
    monkeypatch = None  # direct now-injection, no monkeypatch needed
    assert limiter.acquire("playlists", now=1000.0) is None
    # patch limits() for the pure window test
    limiter.limits = lambda: {"playlists": 2}
    assert limiter.acquire("playlists", now=1001.0) is None
    wait = limiter.acquire("playlists", now=1002.0)
    assert wait is not None and 57 < wait <= 58  # window[0] + 60 - now
    assert limiter.acquire("playlists", now=1061.0) is None  # window expired
    assert limiter.acquire("search", now=1002.0) is None  # other family unlimited


def test_limit_zero_or_negative_is_unlimited():
    limiter = FamilyRateLimiter()
    limiter.limits = lambda: {"playlists": 0, "search": -3}
    for i in range(20):
        assert limiter.acquire("playlists", now=1000.0 + i) is None
        assert limiter.acquire("search", now=1000.0 + i) is None


# --- client integration ---


async def test_11th_playlists_call_within_60s_raises_local_throttle(monkeypatch):
    _settings(monkeypatch, "playlists=10")
    counter = {"n": 0}
    client = make_client(ok_handler(counter))
    for _ in range(10):
        await client.get_playlist("pl1", token="tok")
    assert counter["n"] == 10
    with pytest.raises(ThrottleActiveError) as exc_info:
        await client.get_playlist("pl1", token="tok")
    assert counter["n"] == 10  # no network call for the throttled request
    exc = exc_info.value
    assert exc.code == "local_throttle"
    assert exc.status == 429
    assert exc.family == "playlists"
    assert 0 < exc.remaining <= 60


async def test_other_families_stay_unlimited_during_playlists_throttle(monkeypatch):
    _settings(monkeypatch, "playlists=1")
    counter = {"n": 0}
    client = make_client(ok_handler(counter))
    await client.get_playlist("pl1", token="tok")
    with pytest.raises(ThrottleActiveError):
        await client.get_playlist("pl1", token="tok")
    # tracks family is not configured -> unlimited
    result = await client.get_track("abc", token="tok")
    assert result["ok"] is True
    assert counter["n"] == 2


async def test_empty_config_disables_throttling(monkeypatch):
    _settings(monkeypatch, "")
    counter = {"n": 0}
    client = make_client(ok_handler(counter))
    for _ in range(15):
        await client.get_playlist("pl1", token="tok")
    assert counter["n"] == 15  # no ThrottleActiveError


async def test_throttle_window_expires_after_60s(monkeypatch):
    _settings(monkeypatch, "playlists=1")
    counter = {"n": 0}
    client = make_client(ok_handler(counter))
    await client.get_playlist("pl1", token="tok")
    with pytest.raises(ThrottleActiveError):
        await client.get_playlist("pl1", token="tok")
    # simulate the window sliding past 60 s
    real_now = throttle._now
    throttle._now = lambda: real_now() + 61
    try:
        result = await client.get_playlist("pl1", token="tok")
        assert result["ok"] is True
    finally:
        throttle._now = real_now


def test_watchdog_warns_local_throttle(db, event):
    """WP-3: watchdog_tick turns ThrottleActiveError into a warning with code
    "local_throttle" (German message) and does not crash."""
    import asyncio
    import json
    from datetime import datetime, timedelta, timezone

    from app.models import AppSetting, SpotifyAccount
    from app.scheduler import jobs
    from app.timeutil import to_iso

    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt",
                        expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),
                        authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    db.add(acc)
    db.commit()

    class ThrottledClient:
        async def get_playback_state(self, token):
            raise ThrottleActiveError("player", 45)

    result = asyncio.run(jobs.watchdog_tick(db, ThrottledClient(), now=datetime.now(timezone.utc)))
    codes = {w["code"] for w in result["warnings"]}
    assert "local_throttle" in codes
    msg = next(w["message"] for w in result["warnings"] if w["code"] == "local_throttle")
    assert "Lokales Rate-Limit für player" in msg and "Min." in msg
    stored = json.loads(db.get(AppSetting, "watchdog_last").value)
    assert any(w["code"] == "local_throttle" for w in stored["warnings"])
