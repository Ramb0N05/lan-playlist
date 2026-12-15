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

import logging
import time

logger = logging.getLogger(__name__)

FAMILY_SEARCH = "search"
FAMILY_PLAYLISTS = "playlists"
FAMILY_PLAYER = "player"
FAMILY_TRACKS = "tracks"
FAMILY_ME = "me"
FAMILY_AUDIO_ANALYSIS = "audio_analysis"  # D-453: GET /v1/audio-analysis/{id}
FAMILY_AUDIO_FEATURES = "audio_features"  # D-515: GET /v1/audio-features/{id}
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
    if path.startswith("/audio-analysis"):  # D-453
        return FAMILY_AUDIO_ANALYSIS
    if path.startswith("/audio-features"):  # D-515
        return FAMILY_AUDIO_FEATURES
    if path == "/me" or path.startswith("/me/"):
        return FAMILY_ME
    return FAMILY_OTHER


class QuotaCooldownStore:
    """Process-wide store of per-family cooldown expiry timestamps (epoch seconds).

    D-450: mark() additionally persists the cooldown into the app DB (table
    quota_cooldowns, fire-and-forget); load_persisted() restores them into a
    store at process start, so a QUOTA_EXCEEDED cooldown survives a container
    restart and keeps raising QuotaActiveError without any network call."""

    def __init__(self) -> None:
        self._expiry: dict[str, float] = {}

    def mark(self, family: str, seconds: float, now: float | None = None) -> None:
        """Record a cooldown for `family` that expires `seconds` from `now`."""
        now = time.time() if now is None else now
        expiry = now + max(0.0, float(seconds))
        self._expiry[family] = expiry
        persist_mark(family, expiry)  # D-450: fire-and-forget, never affects the request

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


# D-450: injectable session factory for tests (None -> the app's global factory)
_session_factory = None


def _db_session():
    if _session_factory is not None:
        return _session_factory()
    from ..db import get_session_factory

    return get_session_factory()()


def persist_mark(family: str, expires_at: float) -> None:
    """D-450: write one cooldown row into the app DB (upsert by family).

    Fire-and-forget: any error is logged and has no effect on the caller."""
    try:
        from ..models import QuotaCooldown

        db = _db_session()
        try:
            row = db.get(QuotaCooldown, family)
            if row is None:
                db.add(QuotaCooldown(family=family, expires_at=expires_at))
            else:
                row.expires_at = expires_at
            db.commit()
        finally:
            db.close()
    except Exception:
        logger.warning("could not persist quota cooldown for family %s", family, exc_info=True)


def load_persisted(store: "QuotaCooldownStore | None" = None, now: float | None = None) -> int:
    """D-450: load all non-expired persisted cooldowns into `store` (default: the
    process-wide store) and delete expired rows. Returns the number loaded.
    Called once at process start (main lifespan); never raises."""
    store = store or cooldowns
    now = time.time() if now is None else now
    try:
        from sqlalchemy import select

        from ..models import QuotaCooldown

        db = _db_session()
        try:
            rows = db.execute(select(QuotaCooldown)).scalars().all()
            loaded = 0
            for row in rows:
                if row.expires_at > now:
                    store._expiry[row.family] = row.expires_at
                    loaded += 1
                else:
                    db.delete(row)  # expired: remove
            db.commit()
            return loaded
        finally:
            db.close()
    except Exception:
        logger.warning("could not load persisted quota cooldowns", exc_info=True)
        return 0


# process-wide store shared by all SpotifyClient instances
cooldowns = QuotaCooldownStore()
