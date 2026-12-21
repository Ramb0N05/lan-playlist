"""Central Spotify Web API mock on httpx level (WP-6, D-084).

Speaks the wire format exactly per the official Web API docs (in-repo baseline
D-030/D-072): GET /v1/playlists/{id} carries the top-level snapshot_id and the
embedded paging collection under "items" (entries with the payload under
"item"); GET /v1/playlists/{id}/items and GET /v1/search return paging objects
(total/limit/offset/next); GET /v1/me/player returns 204 without an active
device; write endpoints on playlists return {"snapshot_id": ...}; pause/next
return 204 without a body.

Rate-limit simulation (constructor-configurable):
  rate_limit_after_calls: after this many calls inside the simulated rolling
      30 s window, the next call gets the classic 429 (no reason field,
      Retry-After header) - served once per window-full episode so the client's
      single retry can succeed; None disables it.
  retry_after_s: Retry-After of the classic 429 (default 5).
  quota_after_calls: after this many total calls, every further call gets the
      quota 429 (error.status 429, message "Too many requests", reason
      "QUOTA_EXCEEDED", Retry-After header); None disables it.
  quota_retry_after_s: Retry-After of the quota 429 (default 65000).

S-03: no real Spotify call is ever made - the mock is an httpx.MockTransport.
"""

from __future__ import annotations

import json
import re
import time
from collections import deque

import httpx

API_BASE = "https://api.spotify.com/v1"


def track_payload(track_id: str, name: str | None = None) -> dict:
    return {
        "id": track_id,
        "type": "track",
        "name": name or f"Song {track_id}",
        "uri": f"spotify:track:{track_id}",
        "artists": [{"name": "Künstler"}],
        "duration_ms": 180000,
        "album": {"images": [{"url": f"http://img/{track_id}"}]},
    }


def playlist_item(track_id: str, name: str | None = None) -> dict:
    """One entry of a playlist item collection: payload under "item" (D-072)."""
    return {"added_at": "2024-01-01T00:00:00Z", "item": track_payload(track_id, name)}


class SpotifyApiMock:
    def __init__(
        self,
        *,
        playlist_id: str = "playlist123",
        playlist_items: list[dict] | None = None,
        search_tracks: list[dict] | None = None,
        playback_playing: bool = False,
        shuffle_state: bool = False,
        repeat_state: str = "off",
        rate_limit_after_calls: int | None = None,
        retry_after_s: int = 5,
        quota_after_calls: int | None = None,
        quota_retry_after_s: int = 65000,
    ) -> None:
        self.playlist_id = playlist_id
        self.playlist_items = list(playlist_items or [])
        self.search_tracks = list(search_tracks or [])
        self.playback_playing = playback_playing
        self.shuffle_state = shuffle_state
        self.repeat_state = repeat_state
        self.rate_limit_after_calls = rate_limit_after_calls
        self.retry_after_s = retry_after_s
        self.quota_after_calls = quota_after_calls
        self.quota_retry_after_s = quota_retry_after_s
        self.call_count = 0
        self.calls: list[str] = []
        # MOD-399 (D-089): per-request JSON bodies, parallel to self.calls, so tests can
        # distinguish replace (PUT with "uris" body) from reorder (PUT with range_start)
        self.bodies: list[dict | None] = []
        self.classic_429_count = 0
        self.quota_429_count = 0
        self.snapshot_counter = 0
        self._window: deque[float] = deque()
        self._classic_429_served = False
        self.transport = httpx.MockTransport(self._handle)

    def make_client(self):
        from app.spotify.client import SpotifyClient

        return SpotifyClient(http=httpx.AsyncClient(transport=self.transport))

    # --- rate-limit simulation ---

    def _maybe_429(self) -> httpx.Response | None:
        now = time.time()
        if self.quota_after_calls is not None and self.call_count > self.quota_after_calls:
            self.quota_429_count += 1
            return httpx.Response(
                429,
                headers={"Retry-After": str(self.quota_retry_after_s)},
                json={"error": {"status": 429, "message": "Too many requests", "reason": "QUOTA_EXCEEDED"}},
            )
        if self.rate_limit_after_calls is not None:
            self._window.append(now)
            while self._window and self._window[0] <= now - 30:
                self._window.popleft()
            if len(self._window) <= self.rate_limit_after_calls:
                self._classic_429_served = False  # window no longer full: next episode may 429 again
            if len(self._window) > self.rate_limit_after_calls and not self._classic_429_served:
                self._classic_429_served = True
                self.classic_429_count += 1
                # classic rate limit: no reason field in the body, Retry-After header only
                return httpx.Response(
                    429,
                    headers={"Retry-After": str(self.retry_after_s)},
                    json={"error": {"status": 429, "message": "API rate limit exceeded"}},
                )
        return None

    # --- endpoint routing ---

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.call_count += 1
        method = request.method
        path = request.url.path
        self.calls.append(f"{method} {path}")
        try:
            body = json.loads(request.content.decode()) if request.content else None
        except ValueError:
            body = None
        self.bodies.append(body if isinstance(body, dict) else None)
        limited = self._maybe_429()
        if limited is not None:
            return limited

        if path == "/v1/me/player" and method == "GET":
            if not self.playback_playing:
                return httpx.Response(204)
            current = self.playlist_items[0]["item"] if self.playlist_items else None
            return httpx.Response(200, json={
                "is_playing": True,
                "shuffle_state": self.shuffle_state,
                "repeat_state": self.repeat_state,
                "device": {"id": "dev1", "name": "Lautsprecher", "volume_percent": 80},
                "context": {"uri": f"spotify:playlist:{self.playlist_id}"},
                "item": current,
                "progress_ms": 42000,
            })
        if path == "/v1/me/player/currently-playing" and method == "GET":
            if not self.playback_playing:
                return httpx.Response(204)
            return httpx.Response(200, json={"is_playing": True, "progress_ms": 42000, "item": self.playlist_items[0]["item"] if self.playlist_items else None})
        if path == "/v1/search" and method == "GET":
            limit = int(request.url.params.get("limit", "10"))
            offset = int(request.url.params.get("offset", "0"))
            page = self.search_tracks[offset:offset + limit]
            nxt = offset + limit < len(self.search_tracks)
            return httpx.Response(200, json={"tracks": {"items": page, "total": len(self.search_tracks), "limit": limit, "offset": offset, "next": "n" if nxt else None}})
        m = re.fullmatch(r"/v1/playlists/([^/]+)/items", path)
        if m and method == "GET":
            limit = int(request.url.params.get("limit", "100"))
            offset = int(request.url.params.get("offset", "0"))
            page = self.playlist_items[offset:offset + limit]
            nxt = offset + limit < len(self.playlist_items)
            return httpx.Response(200, json={"items": page, "total": len(self.playlist_items), "limit": limit, "offset": offset, "next": "n" if nxt else None})
        if m and method in ("POST", "DELETE", "PUT"):
            # MOD-399: PUT with a "uris" body is the Replace mode of Update Playlist
            # Items (max 100 uris); PUT with range_start is the Reorder mode. Both
            # return a fresh snapshot_id per the docs.
            # D-631: DELETE expects the current wire format {"items": [{"uri": ...}]}
            # (max 100) - a top-level "uris" array or the legacy "tracks" body is
            # answered with the real 400 "No uris provided", so the mock rejects the
            # old formats like Spotify does.
            if method == "DELETE":
                items = body.get("items") if isinstance(body, dict) else None
                if not isinstance(items, list) or not items or not all(
                    isinstance(i, dict) and isinstance(i.get("uri"), str) for i in items
                ):
                    return httpx.Response(400, json={"error": {"status": 400, "message": "No uris provided"}})
                if len(items) > 100:
                    return httpx.Response(400, json={"error": {"status": 400, "message": "Max 100 items per request"}})
            self.snapshot_counter += 1
            return httpx.Response(200, json={"snapshot_id": f"snap-{self.snapshot_counter}"})
        m = re.fullmatch(r"/v1/playlists/([^/]+)", path)
        if m and method == "GET":
            self.snapshot_counter += 0  # reads do not change the snapshot
            return httpx.Response(200, json={
                "id": m.group(1),
                "name": "LAN Playlist",
                "images": [{"url": "http://img/playlist"}],
                "owner": {"id": "admin", "display_name": "Admin"},
                "snapshot_id": f"snap-{max(self.snapshot_counter, 1)}",
                "items": {
                    "items": self.playlist_items,
                    "total": len(self.playlist_items),
                    "limit": 100,
                    "offset": 0,
                    "next": None,
                },
            })
        m = re.fullmatch(r"/v1/tracks/([^/]+)", path)
        if m and method == "GET":
            return httpx.Response(200, json=track_payload(m.group(1)))
        if path == "/v1/me" and method == "GET":
            return httpx.Response(200, json={"id": "admin", "display_name": "Admin"})
        if path in ("/v1/me/player/pause",) and method == "PUT":
            return httpx.Response(204)
        if path in ("/v1/me/player/next",) and method == "POST":
            return httpx.Response(204)
        if path in ("/v1/me/player/shuffle", "/v1/me/player/repeat") and method == "PUT":
            # D-103: Toggle Playback Shuffle / Set Repeat Mode return 204 per the docs
            return httpx.Response(204)
        if path == "/v1/me/playlists" and method == "POST":
            self.snapshot_counter += 1
            return httpx.Response(201, json={"id": self.playlist_id, "snapshot_id": f"snap-{self.snapshot_counter}"})
        return httpx.Response(404, json={"error": {"status": 404, "message": f"unmocked: {method} {path}"}})
