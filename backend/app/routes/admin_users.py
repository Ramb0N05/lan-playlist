"""User management, lockdown, budget correction, gaming sessions (ANF-072..074, ANF-124..128)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import require_permission
from ..auth.passwords import hash_password
from ..auth.sessions import session_store
from ..db import get_db
from ..models import AppSetting, Event, EventConfig, Role, User, UserEventState
from ..schemas import BudgetCorrectionRequest, GamingSessionRequest, LockdownRequest, LoginDisabledRequest, UserCreateRequest, UserUpdateRequest
from ..services import audit, budget, gaming
from ..timeutil import utcnow_iso

router = APIRouter(prefix="/api/admin", tags=["admin-users"])


def _active_event(db: Session) -> Event | None:
    return db.execute(select(Event).where(Event.status == "active")).scalars().first()


@router.get("/users")
def list_users(db: Session = Depends(get_db), admin: User = Depends(require_permission("users.view"))):
    import json

    from ..models import AuditLog

    users = db.execute(select(User).order_by(User.id)).scalars().all()
    # gaming count is per current day only (valid until the next sunrise reset)
    event = _active_event(db)
    current_day = 1
    if event is not None:
        from ..services.gaming import _current_day_index

        current_day = _current_day_index(db, event)
    gaming_counts: dict[int, int] = {}
    for entry in db.execute(select(AuditLog).where(AuditLog.action == "gaming_session_confirmed")).scalars().all():
        try:
            payload = json.loads(entry.payload_json)
        except Exception:
            continue
        if payload.get("day_index", 1) != current_day:
            continue
        for uid in payload.get("user_ids", []):
            gaming_counts[uid] = gaming_counts.get(uid, 0) + 1
    role_admin_flags = {}
    for r in db.execute(select(Role)).scalars().all():
        role_admin_flags[r.name] = bool(r.is_admin_role)
    return {"users": [{"id": u.id, "username": u.username, "display_name": u.display_name, "role": u.role, "is_admin_role": role_admin_flags.get(u.role, u.role == "admin"), "login_disabled": bool(u.login_disabled), "created_at": u.created_at, "gaming_sessions": gaming_counts.get(u.id, 0)} for u in users]}


@router.post("/users", status_code=201)
def create_user(payload: UserCreateRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("users.manage"))):
    role_name = payload.role
    if role_name is None:
        default_role = db.execute(select(Role).where(Role.is_default == 1)).scalar_one_or_none()
        role_name = default_role.name if default_role else "user"
    if db.get(Role, role_name) is None:
        raise HTTPException(422, {"error": {"code": "bad_role", "message": "Unbekannte Rolle"}})
    if db.execute(select(User).where(User.username == payload.username)).first():
        raise HTTPException(409, {"error": {"code": "exists", "message": "Benutzername bereits vergeben"}})
    # E4: display_name is honored at creation time (same rule as update_user: blank -> None)
    display_name = (payload.display_name or "").strip() or None
    user = User(username=payload.username, role=role_name, password_hash=hash_password(payload.password), login_disabled=0, display_name=display_name, created_at=utcnow_iso())
    db.add(user)
    audit.log_action(db, "login_disabled_change", {"created_user": payload.username, "role": role_name}, actor_user_id=admin.id)
    db.commit()
    return {"id": user.id, "username": user.username, "role": user.role, "display_name": user.display_name}


@router.put("/users/{user_id}")
def update_user(user_id: int, payload: UserUpdateRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("users.edit"))):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Nutzer nicht gefunden"}})
    changes: dict = {}
    if payload.password:
        user.password_hash = hash_password(payload.password)
        changes["password"] = "geändert"  # never log the password itself
    if payload.role is not None:
        role_row = db.get(Role, payload.role)
        if role_row is None:
            raise HTTPException(422, {"error": {"code": "bad_role", "message": "Unbekannte Rolle"}})
        if user.role != payload.role:
            changes["role"] = f"{user.role} -> {payload.role}"
        user.role = payload.role
    if payload.display_name is not None:
        new_dn = payload.display_name.strip() or None
        if user.display_name != new_dn:
            changes["display_name"] = new_dn or "(leer)"
        user.display_name = new_dn
    audit.log_action(db, "login_disabled_change", {"updated_user": user.username, "changes": changes}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, db: Session = Depends(get_db), admin: User = Depends(require_permission("users.manage"))):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Nutzer nicht gefunden"}})
    if user.role == "admin":
        active_admins = db.execute(select(User).where(User.role == "admin", User.login_disabled == 0)).scalars().all()
        if len(active_admins) <= 1:
            raise HTTPException(409, {"error": {"code": "last_admin", "message": "Der letzte aktive Admin kann nicht gelöscht werden (ANF-128)"}})
    session_store.destroy_user(user.id)
    audit.log_action(db, "login_disabled_change", {"deleted_user": user.username, "user_id": user_id}, actor_user_id=admin.id)
    db.delete(user)
    db.commit()
    return {"ok": True}


@router.put("/users/{user_id}/login-disabled")
def set_login_disabled(user_id: int, payload: LoginDisabledRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("users.lock"))):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Nutzer nicht gefunden"}})
    if payload.disabled and user.role == "admin":
        active_admins = db.execute(select(User).where(User.role == "admin", User.login_disabled == 0)).scalars().all()
        if len(active_admins) <= 1:
            raise HTTPException(409, {"error": {"code": "last_admin", "message": "Der letzte aktive Admin kann nicht deaktiviert werden (ANF-128)"}})
    user.login_disabled = 1 if payload.disabled else 0
    if payload.disabled:
        session_store.destroy_user(user.id)  # ANF-124: existing sessions invalidated
    audit.log_action(db, "login_disabled_change", {"user_id": user_id, "disabled": payload.disabled}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True}


@router.put("/lockdown")
def set_lockdown(payload: LockdownRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("users.lockdown"))):  # E3: renamed from lockdown
    row = db.get(AppSetting, "global_lockdown")
    if row is None:
        row = AppSetting(key="global_lockdown", value="1" if payload.enabled else "0")
        db.add(row)
    else:
        row.value = "1" if payload.enabled else "0"
    audit.log_action(db, "lockdown_change", {"enabled": payload.enabled}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True, "global_lockdown": payload.enabled}


@router.put("/users/{user_id}/budget-correction")
def budget_correction(user_id: int, payload: BudgetCorrectionRequest, db: Session = Depends(get_db), actor: User = Depends(require_permission("users.budget.correct"))):  # E3: renamed from budget.correct
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Nutzer nicht gefunden"}})
    # ANF-017/ANF-126: playlist_manager may only correct user/playlist_manager accounts
    if actor.role == "playlist_manager" and target.role == "admin":
        raise HTTPException(403, {"error": {"code": "forbidden", "message": "Budgetkorrektur an Admin nicht erlaubt (ANF-017)"}})
    event = _active_event(db)
    if event is None:
        raise HTTPException(403, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    config = db.get(EventConfig, event.id)
    from ..services.gaming import _current_day_index

    day_index = _current_day_index(db, event)
    state = budget.ensure_state(db, event, config, user_id, day_index)
    budget.add_budget(db, state, payload.delta_sec)
    audit.log_action(
        db, "budget_correction",
        {"event_id": event.id, "user_id": user_id, "delta_sec": payload.delta_sec, "day_index": day_index},
        actor_user_id=actor.id, comment=payload.comment,
    )
    db.commit()
    return {"ok": True, "budget_remaining_sec": state.budget_remaining_sec}


@router.post("/gaming-sessions")
def confirm_gaming_session(payload: GamingSessionRequest, db: Session = Depends(get_db), actor: User = Depends(require_permission("users.gaming.confirm"))):  # E3: renamed from gaming.confirm
    event = _active_event(db)
    if event is None:
        raise HTTPException(403, {"error": {"code": "no_event", "message": "Kein aktives Event"}})
    config = db.get(EventConfig, event.id)
    try:
        result = gaming.confirm_gaming_session(db, event, config, payload.user_ids, payload.bonus_min, actor)
    except gaming.GamingError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.message}})
    return result
