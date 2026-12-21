"""Auth routes: login/logout/me/password (ANF-120..129)."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import SESSION_COOKIE, get_current_user, get_lockdown
from ..auth.passwords import hash_password, verify_password
from ..auth.rate_limit import rate_limiter
from ..auth.sessions import session_store
from ..config import get_settings
from ..db import get_db
from ..models import User, display_name_of
from ..schemas import LoginRequest, PasswordChangeRequest, ProfileUpdateRequest
from ..services import audit

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _error(status_code: int, code: str, message: str):
    raise HTTPException(status_code=status_code, detail={"error": {"code": code, "message": message}})


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    settings = get_settings()
    username_key = f"user:{payload.username.lower()}"
    ip_key = f"ip:{request.client.host if request.client else 'unknown'}"
    for key in (username_key, ip_key):
        remaining = rate_limiter.check(key)
        if remaining > 0:
            audit.log_action(db, "login_failed", {"username": payload.username, "reason": "rate_limited"}, actor_user_id=None)
            db.commit()
            _error(429, "rate_limited", f"Zu viele Fehlversuche. Bitte {int(remaining)} s warten (ANF-123)")
    user = db.execute(select(User).where(User.username == payload.username)).scalar_one_or_none()
    ok = user is not None and verify_password(payload.password, user.password_hash)
    if not ok:
        backoff = max(rate_limiter.record_failure(username_key), rate_limiter.record_failure(ip_key))
        audit.log_action(db, "login_failed", {"username": payload.username, "reason": "bad_credentials"}, actor_user_id=None)
        db.commit()
        if backoff > 0:
            _error(429, "rate_limited", f"Zu viele Fehlversuche. Bitte {int(backoff)} s warten (ANF-123)")
        _error(401, "bad_credentials", "Anmeldedaten ungültig")  # uniform message (ANF-120)
    if user.login_disabled:
        audit.log_action(db, "login_failed", {"username": payload.username, "reason": "disabled"}, actor_user_id=user.id)
        db.commit()
        _error(403, "login_disabled", "Login deaktiviert (ANF-124)")
    if get_lockdown(db) and user.role != "admin":
        audit.log_action(db, "login_failed", {"username": payload.username, "reason": "lockdown"}, actor_user_id=user.id)
        db.commit()
        _error(403, "lockdown", "Globaler Lockdown aktiv (ANF-125)")
    rate_limiter.record_success(username_key)
    rate_limiter.record_success(ip_key)
    record = session_store.create(user.id, settings.session_lifetime_sec)
    audit.log_action(db, "login", {"username": payload.username}, actor_user_id=user.id)
    db.commit()
    response.set_cookie(
        SESSION_COOKIE, record.session_id,
        max_age=settings.session_lifetime_sec,
        httponly=True, samesite="lax",
    )
    # T2: the login response carries the effective permissions as well, so the
    # frontend can derive the admin tabs immediately without a refetch
    from ..auth.dependencies import user_has_permission
    from ..models import PERMISSIONS

    return {
        "username": user.username,
        "display_name": display_name_of(user),
        "role": user.role,
        "permissions": {p: user_has_permission(db, user, p) for p in PERMISSIONS},
    }


@router.post("/logout")
def logout(request: Request, response: Response, user: User = Depends(get_current_user)):
    sid = request.cookies.get(SESSION_COOKIE)
    if sid:
        session_store.destroy(sid)
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from ..auth.dependencies import user_has_permission
    from ..models import PERMISSIONS, Role

    role = db.get(Role, user.role)
    # T2: effective permission matrix (admin role resolves to all true via is_admin_role)
    permissions = {p: user_has_permission(db, user, p) for p in PERMISSIONS}
    return {
        "id": user.id,
        "username": user.username,
        "display_name": display_name_of(user),
        "role": user.role,
        "role_display_name": role.display_name if role else user.role,
        "theme": user.theme or "theme-dark",  # D-452 + D-622: theme plugin id
        "features_visible": bool(user.features_visible if user.features_visible is not None else 1),  # D-603
        "permissions": permissions,
    }



@router.post("/password")
def change_password(payload: PasswordChangeRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not verify_password(payload.old_password, user.password_hash):
        _error(403, "wrong_old_password", "Altes Passwort falsch (ANF-129)")
    user.password_hash = hash_password(payload.new_password)
    db.commit()
    return {"ok": True}
