"""MOD-130: admin log views - backend log (container view) and daemon logs
(transported via the heartbeat "log" field). Admin-only with audit.view."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..auth.dependencies import require_permission
from ..db import get_db
from ..models import User
from ..services import logstore

router = APIRouter(prefix="/api/admin/logs", tags=["admin-logs"])


@router.get("/backend")
def get_backend_logs(limit: int = 100, db=Depends(get_db), admin: User = Depends(require_permission("audit.view"))):
    return {"entries": logstore.backend_logs(limit)}


@router.get("/daemon")
def get_daemon_logs(limit: int = 100, db=Depends(get_db), admin: User = Depends(require_permission("audit.view"))):
    return {"entries": logstore.daemon_logs(limit)}
