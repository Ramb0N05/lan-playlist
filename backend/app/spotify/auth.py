"""Spotify Authorization Code Flow for the two app accounts (ANF-150..152).

Exactly two Spotify accounts are authorized (Development Mode allowlist):
  - admin:    scopes playlist-modify-public, playlist-modify-private
  - playback: scopes user-read-playback-state, user-modify-playback-state

Redirect URI is http://127.0.0.1:{port}/callback (localhost is rejected by
Spotify, ANF-151). The re-auth flow is fully driven from the AdminUI: the
backend builds the authorize URL with a random state, the admin opens it,
copies the full redirected URL back into the dialog, and the backend
validates state and exchanges the code server-side (ANF-152).

Refresh tokens expire 6 months after the original authorization and are
NOT extended by refresh (ANF-151); invalid_grant marks the account as
requiring re-authorization instead of crashing or looping.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

from .client import ACCOUNTS_BASE, SpotifyClient

SCOPES = {
    "admin": "playlist-modify-public playlist-modify-private",
    "playback": "user-read-playback-state user-modify-playback-state",
}

REFRESH_TOKEN_LIFETIME_MONTHS = 6  # ANF-151


@dataclass
class AuthState:
    """In-memory pending authorization states (state -> (account, redirect_uri))."""

    pending: dict[str, tuple[str, str]]

    def new_state(self, account: str, redirect_uri: str = "") -> str:
        state = secrets.token_urlsafe(24)
        self.pending[state] = (account, redirect_uri)
        return state

    def pop(self, state: str) -> tuple[str, str] | None:
        return self.pending.pop(state, None)


def build_authorize_url(client_id: str, redirect_uri: str, account: str, state: str) -> str:
    """Build the Spotify authorize URL with exactly the account's scopes (ANF-150)."""
    if account not in SCOPES:
        raise ValueError(f"unknown spotify account: {account}")
    params = {
        "response_type": "code",
        "client_id": client_id,
        "scope": SCOPES[account],
        "redirect_uri": redirect_uri,
        "state": state,
    }
    return f"{ACCOUNTS_BASE}/authorize?{urlencode(params)}"


def parse_redirected_url(redirected_url: str) -> tuple[str, str]:
    """Extract (code, state) from the full URL the browser was redirected to (ANF-152)."""
    from urllib.parse import parse_qs, urlparse

    parsed = urlparse(redirected_url.strip())
    qs = parse_qs(parsed.query)
    if "error" in qs:
        raise ValueError(f"authorization error: {qs['error'][0]}")
    code_list = qs.get("code")
    state_list = qs.get("state")
    if not code_list or not state_list:
        raise ValueError("redirected URL contains neither code nor state")
    return code_list[0], state_list[0]


async def exchange_authorization(
    client: SpotifyClient,
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
) -> dict:
    """Exchange an authorization code for access/refresh tokens."""
    return await client.exchange_code(code, redirect_uri, client_id, client_secret)


async def refresh_access_token(
    client: SpotifyClient,
    refresh_token: str,
    client_id: str,
    client_secret: str,
) -> dict:
    """Refresh an access token; raises InvalidGrantError on invalid_grant (ANF-151)."""
    return await client.refresh_token(refresh_token, client_id, client_secret)


# shared pending-state store, used by the admin routes and the app-level /callback
auth_states = AuthState(pending={})
