"""Route dependencies: session auth and role enforcement (ANF-120..126).

Roles are enforced in the backend, not only in the frontend (section 5).
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..models import AppSetting, User
from .sessions import session_store

SESSION_COOKIE = "lan_playlist_session"


def get_lockdown(db: Session) -> bool:
    row = db.get(AppSetting, "global_lockdown")
    return bool(row and row.value == "1")


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    settings = get_settings()
    sid = request.cookies.get(SESSION_COOKIE)
    record = session_store.get(
        sid or "", settings.session_lifetime_sec, settings.session_idle_timeout_sec
    ) if sid else None
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": {"code": "unauthorized", "message": "Nicht angemeldet"}},
        )
    user = db.get(User, record.user_id)
    if user is None or user.login_disabled:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": {"code": "unauthorized", "message": "Nicht angemeldet"}},
        )
    if get_lockdown(db) and user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": {"code": "lockdown", "message": "Globaler Lockdown aktiv"}},
        )
    return user


def require_role(*roles: str):
    def dependency(user: User = Depends(get_current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error": {"code": "forbidden", "message": "Keine Berechtigung für diese Aktion"}},
            )
        return user

    return dependency


require_admin = require_role("admin")
require_staff = require_role("admin", "playlist_manager")
require_any_user = require_role("admin", "playlist_manager", "user")
