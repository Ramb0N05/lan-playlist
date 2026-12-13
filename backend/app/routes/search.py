"""Spotify search proxy (ANF-031): frontend never talks to Spotify directly.

WP-4 (D-082): per-user sliding-window rate limit (60 s) on the route plus a
global in-memory server cache for identical queries (key: normalized query +
offset, max 256 entries, oldest evicted first).
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..auth.dependencies import require_any_user
from ..config import get_settings
from ..db import get_db
from ..services.playback import get_valid_token
from ..spotify.client import QuotaActiveError, QuotaExceededError, SpotifyClient, SpotifyError

router = APIRouter(prefix="/api", tags=["search"])

SEARCH_WINDOW_SECONDS = 60.0
SEARCH_CACHE_MAX_ENTRIES = 256

# per-user sliding windows: user.id -> timestamps of the last requests
_search_windows: dict[int, deque[float]] = {}
# global server cache: (normalized query, offset) -> (expires_at, raw client result)
_search_cache: OrderedDict[tuple[str, int], tuple[float, dict]] = OrderedDict()


def _reset_search_state() -> None:
    _search_windows.clear()
    _search_cache.clear()


def _check_search_rate_limit(user_id: int, limit: int, now: float) -> None:
    """Raise HTTP 429 when the user has `limit` or more searches in the last 60 s."""
    window = _search_windows.setdefault(user_id, deque())
    cutoff = now - SEARCH_WINDOW_SECONDS
    while window and window[0] <= cutoff:
        window.popleft()
    if len(window) >= limit:
        wait = max(1, int(window[0] + SEARCH_WINDOW_SECONDS - now) + 1)
        raise HTTPException(429, {"error": {"code": "search_rate_limited", "message": f"Zu viele Suchanfragen - bitte in {wait} Sekunden erneut versuchen"}})
    window.append(now)


def _cache_get(key: tuple[str, int], now: float) -> dict | None:
    hit = _search_cache.get(key)
    if hit is None:
        return None
    expires_at, payload = hit
    if expires_at <= now:
        del _search_cache[key]
        return None
    return payload


def _cache_put(key: tuple[str, int], ttl: float, payload: dict, now: float) -> None:
    _search_cache[key] = (now + ttl, payload)
    _search_cache.move_to_end(key)
    while len(_search_cache) > SEARCH_CACHE_MAX_ENTRIES:
        _search_cache.popitem(last=False)  # evict oldest


def _map_result(result: dict, offset: int, in_playlist_ids: set[str] | None = None) -> dict:
    # MOD-397 (D-087): in_playlist is computed fresh per request against the Song
    # table (never cached - the cache holds the raw Spotify result only)
    in_playlist_ids = in_playlist_ids or set()
    items = [
        {
            "id": t["id"],
            "title": t["name"],
            "artist": ", ".join(a["name"] for a in t.get("artists", [])),
            "duration_ms": t["duration_ms"],
            "cover_url": (t.get("album", {}).get("images") or [{}])[-1].get("url"),
            "in_playlist": t["id"] in in_playlist_ids,
        }
        for t in result.get("tracks", {}).get("items", [])
    ]
    return {"items": items, "total": result.get("tracks", {}).get("total", 0), "offset": offset, "limit": 10}


def _in_playlist_track_ids(db: Session) -> set[str]:
    """MOD-397 (D-087): one bulk query - spotify_track_ids of all songs of the active
    event (privileged included); empty set without an active event."""
    from sqlalchemy import select

    from ..models import Event, Song

    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    if event is None:
        return set()
    return {
        row[0]
        for row in db.execute(select(Song.spotify_track_id).where(Song.event_id == event.id)).all()
    }


@router.get("/search")
async def search(q: str = Query(min_length=1), offset: int = Query(default=0, ge=0), user=Depends(require_any_user), db: Session = Depends(get_db)):
    settings = get_settings()
    now = time.time()
    limit = settings.search_rate_limit_per_user_per_min
    if limit > 0:
        _check_search_rate_limit(user.id, limit, now)
    in_playlist_ids = _in_playlist_track_ids(db)  # MOD-397: fresh per request, incl. cache hits
    cache_key = (q.strip().lower(), offset)
    cache_ttl = settings.search_cache_ttl_sec
    if cache_ttl > 0:
        cached = _cache_get(cache_key, now)
        if cached is not None:
            return _map_result(cached, offset, in_playlist_ids)
    token = await get_valid_token(db, "admin")
    if not token:
        raise HTTPException(503, {"error": {"code": "no_token", "message": "Kein Admin-Token vorhanden"}})
    client = SpotifyClient()
    try:
        result = await client.search_tracks(q, offset, token)
    except (QuotaActiveError, QuotaExceededError) as exc:
        # MOD-380/D-075: quota cooldown -> 503 "temporarily unavailable", never a 502
        remaining = exc.remaining if isinstance(exc, QuotaActiveError) else exc.retry_after
        minutes = max(1, round(remaining / 60))
        raise HTTPException(503, {"error": {"code": "quota_cooldown", "message": f"Suche vorübergehend nicht verfügbar (Spotify-Quote, ~{minutes} Min.)"}})
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    if cache_ttl > 0:
        _cache_put(cache_key, cache_ttl, result, now)
    return _map_result(result, offset, in_playlist_ids)
