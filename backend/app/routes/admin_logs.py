"""MOD-130: admin log views - backend log (container view) and daemon logs
(transported via the heartbeat "log" field). D-106: /backend requires
logs.backend.view, /daemon requires logs.daemon.view (was audit.view)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth.dependencies import require_permission
from ..db import get_db
from ..models import User
from ..services import audit, logstore

router = APIRouter(prefix="/api/admin/logs", tags=["admin-logs"])


@router.get("/backend")
def get_backend_logs(
    limit: int = 100,
    level: str | None = None,
    logger: str | None = None,
    q: str | None = None,
    db=Depends(get_db),
    admin: User = Depends(require_permission("logs.backend.view")),  # D-106
):
    # MOD-374: server-side filters; invalid values are ignored, never 422
    return {"entries": logstore.backend_logs(limit, level=level, logger=logger, q=q)}


@router.get("/daemon")
def get_daemon_logs(
    limit: int = 100,
    level: str | None = None,
    logger: str | None = None,
    q: str | None = None,
    device_id: str | None = None,
    db=Depends(get_db),
    admin: User = Depends(require_permission("logs.daemon.view")),  # D-106
):
    # MOD-374: server-side filters incl. device_id; a non-integer device_id is
    # accepted as a query param and ignored here instead of raising 422
    device: int | None = None
    if device_id not in (None, ""):
        try:
            device = int(device_id)
        except (TypeError, ValueError):
            device = None
    return {"entries": logstore.daemon_logs(limit, level=level, logger=logger, q=q, device_id=device)}


@router.delete("/backend")
def clear_backend_logs(
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("logs.backend.view")),  # D-451
):
    """D-451: delete ALL backend log entries; the clearing itself is audit-logged."""
    count = logstore.clear_backend_logs()
    audit.log_action(db, "logs_clear", {"target": "backend", "deleted": count}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True, "deleted": count}


@router.delete("/daemon")
def clear_daemon_logs(
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("logs.daemon.view")),  # D-451
):
    """D-451: delete ALL daemon log entries; the clearing itself is audit-logged."""
    count = logstore.clear_daemon_logs()
    audit.log_action(db, "logs_clear", {"target": "daemon", "deleted": count}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True, "deleted": count}
