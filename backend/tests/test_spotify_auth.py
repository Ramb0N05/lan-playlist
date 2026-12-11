"""Tests for the Spotify auth flow helpers (ANF-150, ANF-151, ANF-152)."""

import pytest

from app.spotify.auth import (
    SCOPES,
    AuthState,
    build_authorize_url,
    parse_redirected_url,
)


def test_admin_scopes_exact():
    assert SCOPES["admin"] == "playlist-modify-public playlist-modify-private"


def test_playback_scopes_exact():
    assert SCOPES["playback"] == "user-read-playback-state user-modify-playback-state"


def test_authorize_url_contains_exact_scopes_and_127_loopback():
    url = build_authorize_url("cid", "http://127.0.0.1:8000/callback", "admin", "state-1")
    assert url.startswith("https://accounts.spotify.com/authorize?")
    assert "client_id=cid" in url
    assert "response_type=code" in url
    assert "redirect_uri=http%3A%2F%2F127.0.0.1%3A8000%2Fcallback" in url
    assert "state=state-1" in url
    assert "playlist-modify-public" in url and "playlist-modify-private" in url
    assert "user-read-playback-state" not in url


def test_authorize_url_playback_scopes():
    url = build_authorize_url("cid", "http://127.0.0.1:8000/callback", "playback", "s")
    assert "user-read-playback-state" in url
    assert "user-modify-playback-state" in url
    assert "playlist-modify-public" not in url


def test_unknown_account_rejected():
    with pytest.raises(ValueError):
        build_authorize_url("cid", "http://127.0.0.1:8000/callback", "guest", "s")


def test_parse_redirected_url():
    code, state = parse_redirected_url(
        "http://127.0.0.1:8000/callback?code=AQD8...&state=xyz"
    )
    assert code == "AQD8..."
    assert state == "xyz"


def test_parse_redirected_url_error():
    with pytest.raises(ValueError, match="access_denied"):
        parse_redirected_url("http://127.0.0.1:8000/callback?error=access_denied&state=xyz")


def test_parse_redirected_url_missing_code():
    with pytest.raises(ValueError):
        parse_redirected_url("http://127.0.0.1:8000/callback?state=xyz")


def test_auth_state_roundtrip():
    states = AuthState(pending={})
    s1 = states.new_state("admin", "http://127.0.0.1:8000/callback")
    assert states.pop(s1) == ("admin", "http://127.0.0.1:8000/callback")
    assert states.pop(s1) is None  # single use
    assert states.pop("wrong") is None  # ANF-152: wrong state -> 400 at the route
