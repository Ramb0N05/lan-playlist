"""Process-wide quota cooldown store (MOD-380, D-075).

Spotify quota modes return HTTP 429 with a JSON body containing
"reason": "QUOTA_EXCEEDED" plus a Retry-After header that can be much longer
than for classic rate limits (field reports: cooldowns of roughly 17-22
hours; the search bucket is by far the tightest). Quota errors must NOT be
retried automatically: the affected endpoint family is put into a local
cooldown and further requests of that family are short-circuited without a
network call until the cooldown expires.

IMPORTANT: Spotify does not publish the real quota bucket groupings or limits
and they may change at any time. The endpoint families below are a
conservative in-app approximation only, not an official mapping.
"""

from __future__ import annotations

import time

FAMILY_SEARCH = "search"
FAMILY_PLAYLISTS = "playlists"
FAMILY_PLAYER = "player"
FAMILY_TRACKS = "tracks"
FAMILY_ME = "me"
FAMILY_OTHER = "other"

# defensive cooldown when a QUOTA_EXCEEDED 429 carries no Retry-After header
FALLBACK_COOLDOWN_SECONDS = 300.0


def endpoint_family(path: str) -> str:
    """Map a request path to its endpoint family (conservative approximation,
    see module docstring - Spotify publishes no real bucket grouping)."""
    if path.startswith("/search"):
        return FAMILY_SEARCH
    if path.startswith("/playlists") or path.startswith("/me/playlists"):
        return FAMILY_PLAYLISTS
    if path.startswith("/me/player"):
        return FAMILY_PLAYER
    if path.startswith("/tracks"):
        return FAMILY_TRACKS
    if path == "/me" or path.startswith("/me/"):
        return FAMILY_ME
    return FAMILY_OTHER


class QuotaCooldownStore:
    """Process-wide store of per-family cooldown expiry timestamps (epoch seconds)."""

    def __init__(self) -> None:
        self._expiry: dict[str, float] = {}

    def mark(self, family: str, seconds: float, now: float | None = None) -> None:
        """Record a cooldown for `family` that expires `seconds` from `now`."""
        now = time.time() if now is None else now
        self._expiry[family] = now + max(0.0, float(seconds))

    def remaining(self, family: str, now: float | None = None) -> float | None:
        """Seconds left on the cooldown of `family`, or None when no cooldown is active."""
        now = time.time() if now is None else now
        expiry = self._expiry.get(family)
        if expiry is None:
            return None
        left = expiry - now
        if left <= 0:
            del self._expiry[family]
            return None
        return left

    def reset(self) -> None:
        self._expiry.clear()


# process-wide store shared by all SpotifyClient instances
cooldowns = QuotaCooldownStore()
