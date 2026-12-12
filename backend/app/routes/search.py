"""Spotify search proxy (ANF-031): frontend never talks to Spotify directly."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..auth.dependencies import require_any_user
from ..db import get_db
from ..services.playback import get_valid_token
from ..spotify.client import QuotaActiveError, QuotaExceededError, SpotifyClient, SpotifyError

router = APIRouter(prefix="/api", tags=["search"])


@router.get("/search")
async def search(q: str = Query(min_length=1), offset: int = Query(default=0, ge=0), user=Depends(require_any_user), db: Session = Depends(get_db)):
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
    items = [
        {
            "id": t["id"],
            "title": t["name"],
            "artist": ", ".join(a["name"] for a in t.get("artists", [])),
            "duration_ms": t["duration_ms"],
            "cover_url": (t.get("album", {}).get("images") or [{}])[-1].get("url"),
        }
        for t in result.get("tracks", {}).get("items", [])
    ]
    return {"items": items, "total": result.get("tracks", {}).get("total", 0), "offset": offset, "limit": 10}
