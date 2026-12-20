"""Admin plugin routes (PLG-ANF-009): router with prefix /api/admin/plugins.

GET /                     list all packages (installed + state + loaded)
POST /                    multipart upload of a plugin zip (validates manifest +
                          signature, stores in incoming/, installs + loads it)
PUT /{id}                 update enabled / pin_version / config (state.json)
DELETE /{id}              uninstall (deregister + remove from the volume)
POST /{id}/push/{device_id}  push the package zip to a daemon (multipart
                          POST /plugins/upload) + plugin_control load command
GET /ui                   frontend descriptors (tabs, feature flags, themes, bundles)
GET /{id}/logs            recent backend log entries of this plugin

PHS-1 guards these routes with require_admin; PHS-2 switches them to the granular
plugins.manage permission.
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..auth.dependencies import require_permission
from ..config import get_settings
from ..db import get_db
from ..models import PlaybackDevice, User
from ..services import audit
from ..services.playback import get_runtime_token
from .loader import PluginLoader
from .manifest import PluginError
from .registry import get_registry
from .storage import PluginStorage

logger = logging.getLogger("lan-playlist.plugins")

router = APIRouter(prefix="/api/admin/plugins", tags=["admin-plugins"])

_loader: PluginLoader | None = None


def get_storage() -> PluginStorage:
    settings = get_settings()
    pubkey = getattr(settings, "plugins_signing_pubkey", "") or None
    return PluginStorage(
        Path(settings.plugins_dir),
        signing_pubkey=pubkey,
        allow_unsigned=pubkey is None,
        builtin_dir=Path(getattr(settings, "plugins_builtin_dir", "") or "/app/plugins-builtin"),
    )


def get_loader() -> PluginLoader:
    global _loader
    if _loader is None:
        _loader = PluginLoader(get_storage())
    return _loader


def reset_loader() -> None:
    """Test hook: drop the cached loader so a new PLUGINS_DIR takes effect."""
    global _loader
    _loader = None


class PluginUpdate(BaseModel):
    enabled: bool | None = None
    pin_version: str | None = None
    config: dict | None = None
    approve_unsigned: bool | None = None


def _error(exc: PluginError) -> HTTPException:
    status = 404 if exc.code in ("not_found", "unknown_plugin") else 422
    return HTTPException(status_code=status, detail={"error": {"code": exc.code, "message": exc.message}})


@router.get("/")
def list_plugins(db: Session = Depends(get_db), admin: User = Depends(require_permission("plugins.manage"))):  # PLG-ANF-009
    return {"plugins": get_loader().status()}


@router.post("/")
async def upload_plugin(
    file: UploadFile = File(...),
    approve_unsigned: bool = False,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("plugins.manage")),  # PLG-ANF-009
):
    data = await file.read()
    storage = get_storage()
    try:
        zip_path = storage.store_incoming(file.filename or "plugin.zip", data)
        spec, signed = storage.install_zip(zip_path, approve_unsigned=approve_unsigned)
    except PluginError as exc:
        raise _error(exc)
    loader = get_loader()
    try:
        loader.load_zip(zip_path, approve_unsigned=approve_unsigned)
    except PluginError:
        pass  # installed but not loadable (e.g. no backend target) - still listed
    audit.log_action(db, "plugin_upload", {"id": spec.id, "version": spec.version, "signed": signed}, actor_user_id=admin.id)
    db.commit()
    packages = {p["id"]: p for p in loader.status()}
    return {"ok": True, "plugin": packages.get(spec.id, {"id": spec.id, "version": spec.version, "signed": signed})}


def _push_plugin_control(db: Session, plugin_id: str, action: str, config: dict | None = None) -> list:
    """PLG-ANF-013: push a plugin_control command to every reachable daemon (devices
    with a listener_address and a runtime token). Errors are collected, never raised -
    the PUT response stays HTTP 200."""
    from sqlalchemy import select

    results = []
    devices = db.execute(select(PlaybackDevice).where(PlaybackDevice.listener_address.isnot(None))).scalars().all()
    for device in devices:
        entry = {"device_id": device.id, "ok": False}
        try:
            token = get_runtime_token(db, device.id)
            if not token:
                entry["error"] = "no_token"
                results.append(entry)
                continue
            host, _, port = device.listener_address.partition(":")
            args = {"action": action, "plugin_id": plugin_id}
            if action == "config":
                args["config"] = config or {}
            with httpx.Client(timeout=10) as http:
                r = http.post(
                    f"http://{host}:{port}/command",
                    json={"command": "plugin_control", "args": args},
                    headers={"X-Device-Token": token},
                )
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            entry["ok"] = bool(body.get("ok"))
            if not entry["ok"]:
                entry["error"] = (body.get("error") or {}).get("code") or f"HTTP {r.status_code}"
        except Exception as exc:
            entry["error"] = f"push_failed: {exc}"
            logger.warning("plugin_control %s push to device %s failed: %s", action, device.id, exc)
        results.append(entry)
    return results


@router.put("/{plugin_id}")
def update_plugin(
    plugin_id: str,
    body: PluginUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("plugins.manage")),  # PLG-ANF-009
):
    storage = get_storage()
    if body.pin_version is not None and storage.is_builtin(plugin_id):
        raise HTTPException(
            status_code=422,
            detail={"error": {"code": "builtin_not_pinnable", "message": "Eingebaute Plugins können nicht gepinnt werden"}},
        )
    try:
        entry = storage.set_plugin_state(
            plugin_id, enabled=body.enabled, pin_version=body.pin_version, config=body.config
        )
    except PluginError as exc:
        raise _error(exc)
    loader = get_loader()
    if not storage.is_builtin(plugin_id):
        # PLG-ANF-013: builtin plugins are not loaded by the backend (targets daemon);
        # their enabled flag lives in state.json and is pushed to the daemon below
        if body.enabled is True:
            try:
                loader.enable(plugin_id)
            except PluginError as exc:
                raise _error(exc)
        elif body.enabled is False:
            loader.disable(plugin_id)
    if body.approve_unsigned and not storage.is_builtin(plugin_id):
        state = storage.load_state()
        state["plugins"].setdefault(plugin_id, {})["approved_unsigned"] = True
        storage.save_state(state)
    # PLG-ANF-013: config/enabled changes are pushed automatically to all reachable
    # daemons (normally exactly one is connected); push errors never break the PUT
    config_push = _push_plugin_control(db, plugin_id, "config", body.config) if body.config is not None else None
    enabled_push = None
    if body.enabled is not None:
        enabled_push = _push_plugin_control(db, plugin_id, "enable" if body.enabled else "disable")
    audit.log_action(
        db, "plugin_update",
        {"id": plugin_id, "enabled": body.enabled, "pin_version": body.pin_version,
         "config_push": config_push, "enabled_push": enabled_push},
        actor_user_id=admin.id,
    )
    db.commit()
    packages = {p["id"]: p for p in loader.status()}
    return {
        "ok": True,
        "plugin": packages.get(plugin_id, {"id": plugin_id, **entry}),
        "config_push": config_push,
        "enabled_push": enabled_push,
    }


@router.delete("/{plugin_id}")
def delete_plugin(
    plugin_id: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("plugins.manage")),  # PLG-ANF-009
):
    if get_storage().is_builtin(plugin_id):
        # PLG-ANF-013: builtin plugins ship read-only in the image and cannot be removed
        raise HTTPException(
            status_code=422,
            detail={"error": {"code": "builtin_not_removable", "message": "Eingebaute Plugins können nicht gelöscht werden"}},
        )
    loader = get_loader()
    result = loader.uninstall(plugin_id)
    audit.log_action(db, "plugin_uninstall", {"id": plugin_id}, actor_user_id=admin.id)
    db.commit()
    return result


@router.post("/{plugin_id}/push/{device_id}")
async def push_plugin(
    plugin_id: str,
    device_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("plugins.manage")),  # PLG-ANF-009
):
    """PLG-ANF-008: push the package zip to the daemon listener (multipart
    POST /plugins/upload) and trigger plugin_control load afterwards."""
    device = db.get(PlaybackDevice, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail={"error": {"code": "no_device", "message": "Gerät unbekannt"}})
    if not device.listener_address:
        raise HTTPException(status_code=409, detail={"error": {"code": "daemon_unreachable", "message": "Daemon nicht erreichbar (kein Heartbeat)"}})
    token = get_runtime_token(db, device_id)
    if not token:
        raise HTTPException(status_code=409, detail={"error": {"code": "no_token", "message": "Kein Device-Token vorhanden (Token rotieren)"}})
    storage = get_storage()
    pkg_dir = storage.installed_dir_for(plugin_id)
    if pkg_dir is None:
        pkg_dir = storage.builtin_dir_for(plugin_id)  # PLG-ANF-013: builtin packages are zipped on the fly
    zips = sorted(storage.incoming_dir.glob(f"{plugin_id}-*.zip")) if storage.incoming_dir.is_dir() else []
    if not zips and pkg_dir is None:
        raise HTTPException(status_code=404, detail={"error": {"code": "not_found", "message": f"kein Paket für {plugin_id}"}})
    host, _, port = device.listener_address.partition(":")
    base = f"http://{host}:{port}"
    headers = {"X-Device-Token": token}
    async with httpx.AsyncClient(timeout=30) as http:
        if zips:
            data = zips[-1].read_bytes()
            r = await http.post(f"{base}/plugins/upload", files={"file": (zips[-1].name, data, "application/zip")}, headers=headers)
        else:
            # rebuild a zip from the installed dir so the push always works
            import io
            import zipfile

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                for p in sorted(pkg_dir.rglob("*")):
                    if p.is_file():
                        zf.write(p, p.relative_to(pkg_dir))
            data = buf.getvalue()
            r = await http.post(f"{base}/plugins/upload", files={"file": (f"{plugin_id}.zip", data, "application/zip")}, headers=headers)
        upload_result = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"ok": False, "error": {"code": "bad_response", "message": f"HTTP {r.status_code}"}}
        if not upload_result.get("ok"):
            audit.log_action(db, "plugin_push", {"id": plugin_id, "device_id": device_id, "ok": False, "error": upload_result.get("error")}, actor_user_id=admin.id)
            db.commit()
            return {"ok": False, "error": upload_result.get("error", {"code": "upload_failed", "message": "Upload fehlgeschlagen"})}
        r2 = await http.post(f"{base}/command", json={"command": "plugin_control", "args": {"action": "load", "plugin_id": plugin_id}}, headers=headers)
        control_result = r2.json() if r2.headers.get("content-type", "").startswith("application/json") else {"ok": False, "error": {"code": "bad_response", "message": f"HTTP {r2.status_code}"}}
    audit.log_action(db, "plugin_push", {"id": plugin_id, "device_id": device_id, "ok": bool(control_result.get("ok")), "upload_ok": True}, actor_user_id=admin.id)
    db.commit()
    return {"ok": bool(control_result.get("ok")), "upload": upload_result, "control": control_result}


@router.get("/ui")
def plugin_ui_descriptors(db: Session = Depends(get_db), admin: User = Depends(require_permission("plugins.manage"))):  # PLG-ANF-009
    """PLG-ANF-009/011: frontend descriptors contributed by plugins - admin tabs,
    feature flags (from [ui]), themes and javascript bundles (DEC-2)."""
    loader = get_loader()
    registry = get_registry()
    tabs = []
    for descriptor in registry.admin_ui_descriptors():
        try:
            data = descriptor() if callable(descriptor) else descriptor
            if isinstance(data, dict) and data.get("tab"):
                tabs.append(data["tab"])
        except Exception:
            logger.exception("admin.ui descriptor failed")
    # attach the static bundle URL to tabs that declare a bundle (MOD-F1, DEC-2)
    bundle_urls = {}
    for pkg in loader.status():
        spec = loader.loaded.get(pkg["id"], {}).get("spec")
        if spec is None:
            continue
        for mod in spec.modules:
            if mod.target == "frontend" and mod.entry.endswith(".js"):
                bundle_urls[mod.entry] = f"/plugins-static/{pkg['id']}/{mod.entry}"
    for tab in tabs:
        if tab.get("bundle") in bundle_urls:
            tab["url"] = bundle_urls[tab["bundle"]]
    features = []
    themes = []
    bundles = []
    for pkg in loader.status():
        ui = pkg.get("ui") or {}
        if ui.get("flag"):
            features.append({"flag": ui["flag"], "color": ui.get("color"), "icon": ui.get("icon"), "priority": ui.get("priority", 100), "plugin": pkg["id"]})
        if pkg.get("kind") == "theme":
            themes.append({"plugin": pkg["id"], "name": pkg.get("name")})
        spec = loader.loaded.get(pkg["id"], {}).get("spec")
        if spec is not None:
            for mod in spec.modules:
                if mod.target == "frontend" and mod.entry.endswith(".js"):
                    bundles.append({"plugin": pkg["id"], "bundle": mod.entry, "url": f"/plugins-static/{pkg['id']}/{mod.entry}"})
    return {"tabs": tabs, "features": features, "themes": themes, "bundles": bundles}


@router.get("/{plugin_id}/logs")
def plugin_logs(
    plugin_id: str,
    limit: int = 100,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("plugins.manage")),  # PLG-ANF-009
):
    from ..services import logstore

    return {"entries": logstore.backend_logs(min(limit, 500), q=plugin_id)}
