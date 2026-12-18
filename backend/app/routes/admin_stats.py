"""Live stats and export routes (ANF-083, ANF-084, ANF-140..143). Admin only."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import require_permission
from ..db import get_db
from ..models import Event, User
from ..services import stats
from ..timeutil import parse_iso

router = APIRouter(prefix="/api/admin", tags=["admin-stats"])


@router.get("/stats/live")
def live_stats(db: Session = Depends(get_db), admin: User = Depends(require_permission("stats.view"))):
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    if event is None:
        return {"event": None}
    return stats.live_stats(db, event.id)


@router.get("/stats/api-calls")
def api_calls(day: str | None = Query(default=None), db: Session = Depends(get_db), admin: User = Depends(require_permission("stats.view"))):
    """WP-5 (D-083): per-minute API-call curve of one day (default: today in the
    event timezone); only the last 14 days are selectable."""
    try:
        return stats.api_calls_day(db, day)
    except ValueError as exc:
        raise HTTPException(422, {"error": {"code": "invalid_day", "message": f"Ungültiger Tag: {exc} - maximal die letzten 14 Tage sind wählbar"}})


@router.get("/events/{event_id}/export")
def export_event(event_id: int, format: str = Query(default="json", pattern="^(csv|json)$"), db: Session = Depends(get_db), admin: User = Depends(require_permission("stats.export"))):
    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Event nicht gefunden"}})
    # ANF-084/ANF-142: export only after end_ts
    if event.status == "active" and parse_iso(event.end_ts) > datetime.now(timezone.utc):
        raise HTTPException(403, {"error": {"code": "too_early", "message": "Export erst nach Veranstaltungsende möglich (ANF-084)"}})
    content, media_type = stats.export_event(db, event, format)
    return Response(content=content, media_type=media_type, headers={"Content-Disposition": f"attachment; filename=event-{event_id}.{format}"})
