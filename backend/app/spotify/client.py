"""Spotify Web API client (ANF-155).

Only the endpoints whitelisted in ANF-155 are implemented here; no other
Spotify endpoint may be called from anywhere in the codebase:

  GET    /v1/tracks/{id}
  GET    /v1/search
  POST   /v1/me/playlists
  GET    /v1/playlists/{id}
  POST   /v1/playlists/{id}/items
  DELETE /v1/playlists/{id}/items
  PUT    /v1/playlists/{id}/items
  GET    /v1/me/player
  GET    /v1/me/player/currently-playing
  PUT    /v1/me/player/play
  PUT    /v1/me/player/pause
  PUT    /v1/me/player/volume
  POST   /v1/me/player/next
  PUT    /v1/me/player/shuffle
  PUT    /v1/me/player/repeat

(D-103: the last two are beyond the original ANF-155 whitelist - Toggle Playback
Shuffle and Set Repeat Mode on Playback, both verified against
developer.spotify.com. D-453: GET /v1/audio-analysis/{id} additionally feeds the
per-song waveform.)

All calls use a user token of the admin account (metadata/playlist) or the
playback account (player control); client credentials are never used
(ANF-154). Error handling is defensive per NFR-013: 429 with Retry-After
triggers exactly one delayed retry, 403/invalid_grant/5xx raise typed
errors that the UI can render.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from . import metrics
from .quota import FALLBACK_COOLDOWN_SECONDS, cooldowns, endpoint_family
from .throttle import family_limiter

logger = logging.getLogger(__name__)

API_BASE = "https://api.spotify.com/v1"
ACCOUNTS_BASE = "https://accounts.spotify.com"

SEARCH_LIMIT_MAX = 10  # ANF-031: API maximum for track search


class SpotifyError(Exception):
    """Base class for typed Spotify errors (NFR-013)."""

    def __init__(self, message: str, status: int | None = None, code: str = "spotify_error"):
        super().__init__(message)
        self.status = status
        self.code = code


class RateLimitedError(SpotifyError):
    def __init__(self, retry_after: float):
        super().__init__(f"rate limited, retry after {retry_after}s", status=429, code="rate_limited")
        self.retry_after = retry_after


class ForbiddenError(SpotifyError):
    def __init__(self, message: str = "forbidden by Spotify (403)"):
        super().__init__(message, status=403, code="forbidden")


class InvalidGrantError(SpotifyError):
    """Refresh token invalid/expired -> account needs re-auth (ANF-151)."""

    def __init__(self, message: str = "invalid_grant: re-authorization required"):
        super().__init__(message, status=400, code="invalid_grant")


class ServerError(SpotifyError):
    def __init__(self, status: int):
        super().__init__(f"Spotify server error ({status})", status=status, code="server_error")


class QuotaExceededError(SpotifyError):
    """MOD-380: 429 with body reason QUOTA_EXCEEDED. Never retried; a local
    cooldown for the endpoint family has been recorded by the caller."""

    def __init__(self, family: str, retry_after: float):
        super().__init__(
            f"Spotify quota exceeded for {family}, retry after {retry_after}s",
            status=429,
            code="quota_exceeded",
        )
        self.family = family
        self.retry_after = retry_after


class QuotaActiveError(SpotifyError):
    """MOD-380: a cooldown for this endpoint family is active; raised without
    any network call (D-075)."""

    def __init__(self, family: str, remaining: float):
        super().__init__(
            f"Spotify quota cooldown active for {family}, {remaining:.0f}s remaining",
            status=429,
            code="quota_cooldown",
        )
        self.family = family
        self.remaining = remaining


class ThrottleActiveError(SpotifyError):
    """WP-3 (D-081): the local per-family rate limit (sliding 60 s window) is
    reached; raised without any network call, carries family and remaining seconds."""

    def __init__(self, family: str, remaining: float):
        super().__init__(
            f"local rate limit active for {family}, {remaining:.0f}s remaining",
            status=429,
            code="local_throttle",
        )
        self.family = family
        self.remaining = remaining


def _parse_429_reason(response: httpx.Response) -> str | None:
    """MOD-380: extract error.reason from a 429 JSON body (e.g. QUOTA_EXCEEDED)."""
    try:
        body = response.json()
    except ValueError:
        return None
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        reason = err.get("reason")
        return reason if isinstance(reason, str) else None
    return None


class SpotifyClient:
    """Thin async wrapper around the whitelisted Web API endpoints."""

    def __init__(self, http: httpx.AsyncClient | None = None, max_retries: int = 1):
        self._http = http
        self._owns_http = http is None
        self._max_retries = max_retries

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=30.0)
        return self._http

    async def close(self) -> None:
        if self._http is not None and self._owns_http:
            await self._http.aclose()
            self._http = None

    @staticmethod
    def _log_429(method: str, path: str, response: httpx.Response, retry_after: float, outcome: str) -> None:
        """MOD-358: log every 429 with method, path, Retry-After (seconds) and the
        exact reason from the response body when present (both the retry path and
        the RateLimitedError raise path)."""
        reason = None
        try:
            body = response.json()
            err = body.get("error") if isinstance(body, dict) else None
            if isinstance(err, dict):
                reason = err.get("message") or err.get("reason")
            elif isinstance(err, str):
                reason = err
        except ValueError:
            pass
        if not reason and response.text:
            reason = response.text[:200]
        logger.warning(
            "Spotify 429 on %s %s, Retry-After %.1fs, %s%s",
            method, path, retry_after, outcome,
            f", reason: {reason}" if reason else "",
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        """Perform a request with defensive 429/403/5xx handling (ANF-153, NFR-013)."""
        # MOD-380: an active quota cooldown short-circuits without any network call
        family = endpoint_family(path)
        cooldown_left = cooldowns.remaining(family)
        if cooldown_left is not None:
            raise QuotaActiveError(family, cooldown_left)
        # WP-3: local per-family rate guard right after the quota cooldown check
        throttle_left = family_limiter.acquire(family)
        if throttle_left is not None:
            raise ThrottleActiveError(family, throttle_left)
        client = await self._client()
        url = f"{API_BASE}{path}"
        headers = {"Authorization": f"Bearer {token}"}
        attempt = 0
        while True:
            response = await client.request(method, url, headers=headers, params=params, json=json)
            # WP-5 (D-083): record every real network response (429 and errors included);
            # cooldown/throttle short-circuits above never reach this point
            if response.status_code == 429:
                metrics.record_call(family, metrics.OUTCOME_QUOTA_EXCEEDED if _parse_429_reason(response) == "QUOTA_EXCEEDED" else metrics.OUTCOME_RATE_LIMITED)
            elif response.status_code < 400:
                metrics.record_call(family, metrics.OUTCOME_OK)
            else:
                metrics.record_call(family, metrics.OUTCOME_ERROR)
            if response.status_code == 429:
                retry_after = float(response.headers.get("Retry-After", "5"))
                if _parse_429_reason(response) == "QUOTA_EXCEEDED":
                    # quota exhaustion: NEVER retry, record a local cooldown for the
                    # endpoint family (defensively 300 s when Retry-After is missing)
                    seconds = retry_after if "Retry-After" in response.headers else FALLBACK_COOLDOWN_SECONDS
                    cooldowns.mark(family, seconds)
                    self._log_429(method, path, response, retry_after, "QUOTA_EXCEEDED, cooldown recorded, raising QuotaExceededError (never retried)")
                    raise QuotaExceededError(family, retry_after)
                if attempt < self._max_retries and retry_after <= 120:
                    # cap the retry sleep: Retry-After can be hours and must never
                    # block a scheduler job for that long
                    attempt += 1
                    self._log_429(method, path, response, retry_after, "retrying once after the wait")
                    await asyncio.sleep(retry_after)
                    continue
                self._log_429(method, path, response, retry_after, "giving up, raising RateLimitedError")
                raise RateLimitedError(retry_after)
            if response.status_code == 403:
                raise ForbiddenError()
            if response.status_code in (400, 401) and response.text and "invalid_grant" in response.text:
                raise InvalidGrantError()
            if response.status_code >= 500:
                raise ServerError(response.status_code)
            if response.status_code == 204 or not response.content:
                return None
            if response.status_code >= 400:
                # D-631: log method, path and request body keys on any >=400 so future
                # wire-format regressions are visible without a reproduction
                logger.warning(
                    "Spotify error %s on %s %s, body keys: %s, response: %s",
                    response.status_code, method, path,
                    sorted(json.keys()) if isinstance(json, dict) else json,
                    response.text[:200],
                )
                raise SpotifyError(
                    f"Spotify error {response.status_code}: {response.text[:200]}",
                    status=response.status_code,
                )
            try:
                return response.json()
            except ValueError:
                # 2xx with empty/non-JSON body (e.g. 200 on pause/next): success, no payload
                return None

    # --- Track metadata & search (admin account token) ---

    async def get_track(self, track_id: str, token: str) -> dict[str, Any]:
        return await self._request("GET", f"/tracks/{track_id}", token=token)

    async def get_audio_analysis(self, track_id: str, token: str) -> dict[str, Any]:
        """D-453: GET /v1/audio-analysis/{id} - sections/segments/beats/bars with
        timestamps, duration and loudness (dB). Own family "audio_analysis", so a
        QUOTA_EXCEEDED cooldown postpones the waveform fetch cleanly."""
        return await self._request("GET", f"/audio-analysis/{track_id}", token=token)

    async def get_audio_features(self, track_id: str, token: str) -> dict[str, Any]:
        """D-515: GET /v1/audio-features/{id} - key (0-11) and mode (0 = minor, 1 = major)
        per track. Own family "audio_features". The endpoint answers a permanent 403 for
        non-grandfathered apps since 27.11.2024 - callers handle ForbiddenError per D-469."""
        return await self._request("GET", f"/audio-features/{track_id}", token=token)

    async def search_tracks(self, query: str, offset: int, token: str, limit: int = SEARCH_LIMIT_MAX) -> dict[str, Any]:
        limit = max(1, min(limit, SEARCH_LIMIT_MAX))
        return await self._request(
            "GET", "/search",
            token=token,
            params={"q": query, "type": "track", "limit": limit, "offset": max(0, offset)},
        )

    # --- Playlist management (admin account token, ANF-045) ---

    async def create_playlist(self, name: str, public: bool, token: str) -> dict[str, Any]:
        return await self._request(
            "POST", "/me/playlists",
            token=token,
            json={"name": name, "public": public},
        )

    async def get_playlist(self, playlist_id: str, token: str) -> dict[str, Any]:
        # MOD-377: Get Playlist accepts only market/fields/additional_types today;
        # limit/offset belong to Get Playlist Items (the embedded items collection
        # in the response is a paging object with its own limit/offset/total).
        # No `fields` filter: Spotify's fields filter silently drops nested item
        # subfields; the default response always has full items.
        return await self._request("GET", f"/playlists/{playlist_id}", token=token)

    async def add_items(self, playlist_id: str, uris: list[str], token: str, position: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"uris": uris[:100]}
        if position is not None:
            body["position"] = position
        return await self._request("POST", f"/playlists/{playlist_id}/items", token=token, json=body)

    async def remove_items(self, playlist_id: str, uris: list[str], snapshot_id: str, token: str) -> dict[str, Any]:
        # ANF-156/D-631: DELETE /v1/playlists/{id}/items takes a top-level "items"
        # array of {"uri": ...} objects (max 100, wire format per the current Web
        # API docs - a top-level "uris" array or the legacy "tracks" body is rejected
        # with 400 "No uris provided") plus the top-level snapshot_id when known.
        body: dict[str, Any] = {"items": [{"uri": u} for u in uris[:100]]}
        if snapshot_id:
            body["snapshot_id"] = snapshot_id
        return await self._request(
            "DELETE", f"/playlists/{playlist_id}/items",
            token=token,
            json=body,
        )

    async def get_playlist_items(self, playlist_id: str, token: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """GET /v1/playlists/{id}/items - paginated track listing per the official
        read-playlists tutorial (paginate via offset/next until next is null).
        No `fields` filter on purpose: it silently strips nested track fields."""
        return await self._request(
            "GET", f"/playlists/{playlist_id}/items", token=token,
            params={"limit": min(100, limit), "offset": max(0, offset)},
        )

    async def get_current_user_profile(self, token: str) -> dict[str, Any]:
        """GET /v1/me - identity (id/display_name/email) of the authorized Spotify user."""
        return await self._request("GET", "/me", token=token)

    async def reorder_items(self, playlist_id: str, range_start: int, insert_before: int, token: str, snapshot_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"range_start": range_start, "insert_before": insert_before}
        if snapshot_id:
            body["snapshot_id"] = snapshot_id
        return await self._request("PUT", f"/playlists/{playlist_id}/items", token=token, json=body)

    async def replace_items(self, playlist_id: str, uris: list[str], token: str) -> dict[str, Any]:
        # MOD-399 (D-089): Replace mode of PUT /v1/playlists/{id}/items - uris in the
        # body (max 100 per request, no snapshot_id needed); response carries a new
        # snapshot_id. Same family/throttle/metrics/retry handling via _request.
        return await self._request("PUT", f"/playlists/{playlist_id}/items", token=token, json={"uris": uris[:100]})

    # --- Playback control (playback account token, ANF-109) ---

    async def get_playback_state(self, token: str) -> dict[str, Any] | None:
        return await self._request("GET", "/me/player", token=token)

    async def get_currently_playing(self, token: str) -> dict[str, Any] | None:
        return await self._request("GET", "/me/player/currently-playing", token=token)

    async def start_playback(self, token: str, context_uri: str | None = None, device_id: str | None = None) -> Any:
        params = {"device_id": device_id} if device_id else None
        body = {"context_uri": context_uri} if context_uri else {}
        # PUT, not POST: the play endpoint is PUT /v1/me/player/play (POST returns 405)
        return await self._request("PUT", "/me/player/play", token=token, params=params, json=body or None)

    async def pause_playback(self, token: str, device_id: str | None = None) -> Any:
        params = {"device_id": device_id} if device_id else None
        return await self._request("PUT", "/me/player/pause", token=token, params=params)

    async def set_volume(self, token: str, percent: int, device_id: str | None = None) -> Any:
        params: dict[str, Any] = {"volume_percent": max(0, min(100, percent))}
        if device_id:
            params["device_id"] = device_id
        return await self._request("PUT", "/me/player/volume", token=token, params=params)

    async def next_track(self, token: str, device_id: str | None = None) -> Any:
        params = {"device_id": device_id} if device_id else None
        return await self._request("POST", "/me/player/next", token=token, params=params)

    async def set_shuffle(self, token: str, state: bool, device_id: str | None = None) -> Any:
        """D-103: PUT /v1/me/player/shuffle?state={true|false} (Toggle Playback Shuffle,
        verified against developer.spotify.com; returns 204)."""
        params: dict[str, Any] = {"state": "true" if state else "false"}
        if device_id:
            params["device_id"] = device_id
        return await self._request("PUT", "/me/player/shuffle", token=token, params=params)

    async def set_repeat(self, token: str, state: str, device_id: str | None = None) -> Any:
        """D-103: PUT /v1/me/player/repeat?state={off|track|context} (Set Repeat Mode on
        Playback, verified against developer.spotify.com; returns 204)."""
        params: dict[str, Any] = {"state": state}
        if device_id:
            params["device_id"] = device_id
        return await self._request("PUT", "/me/player/repeat", token=token, params=params)

    # --- Token endpoints (accounts.spotify.com) ---

    async def exchange_code(self, code: str, redirect_uri: str, client_id: str, client_secret: str) -> dict[str, Any]:
        client = await self._client()
        response = await client.post(
            f"{ACCOUNTS_BASE}/api/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            },
            auth=(client_id, client_secret),
        )
        if response.status_code == 400 and "invalid_grant" in response.text:
            raise InvalidGrantError()
        if response.status_code >= 400:
            raise SpotifyError(f"token exchange failed ({response.status_code})", status=response.status_code)
        return response.json()

    async def refresh_token(self, refresh_token: str, client_id: str, client_secret: str) -> dict[str, Any]:
        client = await self._client()
        response = await client.post(
            f"{ACCOUNTS_BASE}/api/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            auth=(client_id, client_secret),
        )
        if response.status_code == 400 and "invalid_grant" in response.text:
            raise InvalidGrantError()
        if response.status_code >= 400:
            raise SpotifyError(f"token refresh failed ({response.status_code})", status=response.status_code)
        return response.json()


def now_epoch() -> int:
    return int(time.time())
