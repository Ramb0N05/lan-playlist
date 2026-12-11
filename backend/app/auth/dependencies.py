"""Route dependencies: session auth and role/permission enforcement (ANF-120..126).

Permissions come from the roles table (granular matrix); the admin role has
all permissions fixed. Enforcement happens in the backend, not only in the
frontend (section 5).
"""

from __future__ import annotations

import json

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..models import AppSetting, Role, User
from .sessions import session_store

SESSION_COOKIE = "lan_playlist_session"


def get_lockdown(db: Session) -> bool:
    row = db.get(AppSetting, "global_lockdown")
    return bool(row and row.value == "1")


def user_has_permission(db: Session, user: User, permission: str) -> bool:
    role = db.get(Role, user.role)
    if role is None:
        return user.role == "admin"
    if role.is_admin_role:
        return True  # admin role: all permissions fixed
    try:
        perms = json.loads(role.permissions or "{}")
    except Exception:
        perms = {}
    return bool(perms.get(permission))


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
    if get_lockdown(db) and not user_has_permission(db, user, "lockdown"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": {"code": "lockdown", "message": "Globaler Lockdown aktiv"}},
        )
    return user


def require_permission(permission: str):
    def dependency(request: Request, db: Session = Depends(get_db)) -> User:
        user = get_current_user(request, db)
        if not user_has_permission(db, user, permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error": {"code": "forbidden", "message": "Keine Berechtigung für diese Aktion"}},
            )
        return user

    return dependency


def require_admin(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_current_user(request, db)
    role = db.get(Role, user.role)
    if not (role and role.is_admin_role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error": {"code": "forbidden", "message": "Keine Berechtigung für diese Aktion"}},
        )
    return user


# convenience wrappers mapped onto the permission matrix
require_staff = require_permission("playlist.edit")  # playlist direct edit + staff functions
require_any_user = require_permission("__any__")


def _any_user(request: Request, db: Session = Depends(get_db)) -> User:
    return get_current_user(request, db)


require_any_user = _any_user
