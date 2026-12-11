"""Role management (Rollenverwaltung): create/edit/delete roles with display
name and granular permission matrix; exactly one default role; the admin role
is protected (all permissions fixed, cannot be deleted, only display name)."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import require_permission
from ..db import get_db
from ..models import ALL_PERMISSIONS, PERMISSIONS, Role, User
from ..services import audit

router = APIRouter(prefix="/api/admin/roles", tags=["admin-roles"])


def _serialize(role: Role) -> dict:
    try:
        perms = json.loads(role.permissions or "{}")
    except Exception:
        perms = {}
    return {
        "name": role.name,
        "display_name": role.display_name,
        "permissions": perms,
        "is_default": bool(role.is_default),
        "is_admin_role": bool(role.is_admin_role),
        "user_count": 0,
    }


@router.get("")
def list_roles(db: Session = Depends(get_db), admin: User = Depends(require_permission("roles.manage"))):
    roles = db.execute(select(Role).order_by(Role.name)).scalars().all()
    users = db.execute(select(User)).scalars().all()
    counts: dict[str, int] = {}
    for u in users:
        counts[u.role] = counts.get(u.role, 0) + 1
    result = [_serialize(r) for r in roles]
    for r in result:
        r["user_count"] = counts.get(r["name"], 0)
    return {"roles": result, "all_permissions": PERMISSIONS}


@router.post("", status_code=201)
def create_role(payload: dict, db: Session = Depends(get_db), admin: User = Depends(require_permission("roles.manage"))):
    name = (payload.get("name") or "").strip()
    if not name or not name.replace("_", "").isalnum():
        raise HTTPException(422, {"error": {"code": "bad_name", "message": "Rollenname ungültig (nur Buchstaben/Zahlen/Unterstrich)"}})
    if db.get(Role, name):
        raise HTTPException(409, {"error": {"code": "exists", "message": "Rolle existiert bereits"}})
    perms = {p: bool(payload.get("permissions", {}).get(p)) for p in PERMISSIONS}
    role = Role(
        name=name,
        display_name=(payload.get("display_name") or name).strip() or name,
        permissions=json.dumps(perms),
        is_default=0,
        is_admin_role=0,
    )
    db.add(role)
    if payload.get("is_default"):
        _set_default(db, name)
    audit.log_action(db, "config_change", {"role_created": name, "key": "role", "old_value": None, "new_value": name}, actor_user_id=admin.id)  # MOD-140
    db.commit()
    return _serialize(role)


@router.put("/{name}")
def update_role(name: str, payload: dict, db: Session = Depends(get_db), admin: User = Depends(require_permission("roles.manage"))):
    role = db.get(Role, name)
    if role is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Rolle nicht gefunden"}})
    if payload.get("display_name") is not None:
        role.display_name = payload["display_name"].strip() or role.name
    if not role.is_admin_role:
        # admin role keeps all permissions fixed
        if "permissions" in payload:
            role.permissions = json.dumps({p: bool(payload["permissions"].get(p)) for p in PERMISSIONS})
        if payload.get("is_default"):
            _set_default(db, name)
    audit.log_action(db, "config_change", {"role_updated": name, "key": "role", "old_value": name, "new_value": name}, actor_user_id=admin.id)  # MOD-140
    db.commit()
    return _serialize(role)


@router.delete("/{name}")
def delete_role(name: str, db: Session = Depends(get_db), admin: User = Depends(require_permission("roles.manage"))):
    role = db.get(Role, name)
    if role is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Rolle nicht gefunden"}})
    if role.is_admin_role:
        raise HTTPException(409, {"error": {"code": "protected", "message": "Die Admin-Rolle kann nicht gelöscht werden"}})
    if role.is_default:
        raise HTTPException(409, {"error": {"code": "default_role", "message": "Die Standardrolle kann nicht gelöscht werden – zuerst eine andere Rolle als Standard setzen"}})
    users_with_role = db.execute(select(User).where(User.role == name)).first()
    if users_with_role:
        raise HTTPException(409, {"error": {"code": "in_use", "message": "Rolle wird noch von Nutzern verwendet"}})
    audit.log_action(db, "config_change", {"role_deleted": name, "key": "role", "old_value": name, "new_value": None}, actor_user_id=admin.id)  # MOD-140
    db.delete(role)
    db.commit()
    return {"ok": True}


def _set_default(db: Session, name: str) -> None:
    for r in db.execute(select(Role)).scalars().all():
        r.is_default = 1 if r.name == name else 0


@router.get("/default")
def get_default_role(db: Session = Depends(get_db), admin: User = Depends(require_permission("roles.manage"))):
    role = db.execute(select(Role).where(Role.is_default == 1)).scalar_one_or_none()
    return {"default_role": role.name if role else "user"}
