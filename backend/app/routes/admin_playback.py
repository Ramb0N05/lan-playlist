"""Monitoring and playback control routes (ANF-076..081, ANF-109). Admin only."""

from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import get_current_user, require_permission, user_has_permission
from ..db import get_db
from ..models import PlaybackDevice, User
from ..schemas import VolumeChannelRequest
from ..services import audit
from ..services.playback import daemon_action, get_monitoring_status, hash_token, store_device_token, webapi_action
from ..services.volume import get_volume_channel, set_volume_channel
from ..spotify.client import SpotifyClient, SpotifyError

router = APIRouter(prefix="/api/admin", tags=["admin-playback"])

# per-action permission map: volume set actions need controls.volume, every other
# playback action keeps monitoring.control
WEBAPI_ACTION_PERMISSIONS = {"volume": "controls.volume"}
DAEMON_ACTION_PERMISSIONS = {"volume": "controls.volume", "device_volume": "controls.volume"}


def _require_action_permission(db: Session, user: User, permission: str) -> None:
    if not user_has_permission(db, user, permission):
        raise HTTPException(403, {"error": {"code": "forbidden", "message": "Keine Berechtigung für diese Aktion"}})


@router.get("/playback/status")
async def playback_status(db: Session = Depends(get_db), admin: User = Depends(require_permission("monitoring.view"))):
    return await get_monitoring_status(db)


@router.post("/playback/webapi/{action}")
async def webapi_control(action: str, payload: dict | None = None, db: Session = Depends(get_db), admin: User = Depends(get_current_user)):
    if action not in ("play", "pause", "volume", "start_playlist", "next", "shuffle", "repeat"):  # D-103 adds shuffle/repeat
        raise HTTPException(422, {"error": {"code": "unknown_action", "message": f"Unbekannte Aktion: {action}"}})
    _require_action_permission(db, admin, WEBAPI_ACTION_PERMISSIONS.get(action, "monitoring.control"))
    try:
        result = await webapi_action(db, action, SpotifyClient(), admin.id, payload.get("args") if payload else None)
    except SpotifyError as exc:
        raise HTTPException(502, {"error": {"code": exc.code, "message": str(exc)}})
    return result


@router.post("/playback/daemon/{device_id}/{action}")
async def daemon_control(device_id: int, action: str, payload: dict | None = None, db: Session = Depends(get_db), admin: User = Depends(get_current_user)):
    if action not in ("play", "pause", "volume", "device_volume", "get_volume", "get_device_volume", "open_playlist", "client_start", "client_restart", "list_devices", "set_device", "next", "set_shuffle", "set_loop", "waveform_record"):  # D-103 adds next/set_shuffle/set_loop; D-516 adds waveform_record
        raise HTTPException(422, {"error": {"code": "unknown_action", "message": f"Unbekannte Aktion: {action}"}})
    _require_action_permission(db, admin, DAEMON_ACTION_PERMISSIONS.get(action, "monitoring.control"))
    result = await daemon_action(db, device_id, action, admin.id, payload.get("args") if payload else None)
    # MOD-352: keep the stored daemon report in sync with the device state that
    # list_devices/set_device just returned, so the dropdown, the "(Standard)" marker
    # and the reload preselection reflect the daemon immediately
    if action in ("list_devices", "set_device") and isinstance(result, dict) and result.get("ok"):
        device = db.get(PlaybackDevice, device_id)
        state = result.get("state") or {}
        devices_list = state.get("devices")
        if device is not None and isinstance(devices_list, list):
            import json

            try:
                report = json.loads(device.last_report_json) if device.last_report_json else {}
            except Exception:
                report = {}
            report["audio_devices"] = devices_list
            default = next((d.get("id") for d in devices_list if isinstance(d, dict) and d.get("is_default")), None)
            if default is not None:
                report["default_device"] = default
            device.last_report_json = json.dumps(report, ensure_ascii=False)
            db.commit()
    return result


@router.put("/playback/auto-disable-shuffle")
async def set_auto_disable_shuffle(payload: dict, db: Session = Depends(get_db), admin: User = Depends(require_permission("monitoring.control"))):
    """D-103: global watchdog flag - when enabled, each tick disables an active
    client shuffle (daemon channel first, Web API fallback). Audit: config_change."""
    from ..models import AppSetting

    enabled = bool(payload.get("enabled"))
    row = db.get(AppSetting, "auto_disable_shuffle")
    old = bool(row and row.value == "1")
    if row is None:
        row = AppSetting(key="auto_disable_shuffle", value="1" if enabled else "0")
        db.add(row)
    else:
        row.value = "1" if enabled else "0"
    audit.log_action(
        db, "config_change",
        {"key": "auto_disable_shuffle", "old_value": old, "new_value": enabled},
        actor_user_id=admin.id,
    )
    db.commit()
    return {"ok": True, "auto_disable_shuffle": enabled}


@router.get("/playback/volume-channel")
def get_volume_channel_route(db: Session = Depends(get_db), admin: User = Depends(require_permission("controls.volume"))):
    """Global volume channel (webapi|daemon_os|daemon_spotify) used by all volume set operations."""
    return {"channel": get_volume_channel(db)}


@router.put("/playback/volume-channel")
def put_volume_channel_route(payload: VolumeChannelRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("controls.volume"))):
    """Persist the global volume channel in app_settings. Audit: config_change."""
    try:
        set_volume_channel(db, payload.channel, admin.id)
    except ValueError as exc:
        raise HTTPException(422, {"error": {"code": "invalid_channel", "message": str(exc)}})
    return {"ok": True, "channel": payload.channel}


@router.post("/devices", status_code=201)
def register_device(payload: dict, db: Session = Depends(get_db), admin: User = Depends(require_permission("device.manage"))):
    from ..timeutil import utcnow_iso

    device = PlaybackDevice(
        name=payload.get("name") or "Wiedergabe-PC",
        device_token_hash="pending",
        restart_on_exit=1 if payload.get("restart_on_exit", True) else 0,
        created_at=utcnow_iso(),
    )
    db.add(device)
    db.commit()
    return {"id": device.id, "name": device.name}


@router.get("/devices")
def list_devices(db: Session = Depends(get_db), admin: User = Depends(require_permission("device.manage"))):
    devices = db.execute(select(PlaybackDevice)).scalars().all()
    return {"devices": [{"id": d.id, "name": d.name, "last_seen": d.last_seen, "spotify_process_status": d.spotify_process_status, "listener_address": d.listener_address, "restart_on_exit": bool(d.restart_on_exit), "daemon_version": d.daemon_version} for d in devices]}  # D-500: daemon_version


@router.put("/devices/{device_id}/token")
def rotate_token(device_id: int, db: Session = Depends(get_db), admin: User = Depends(require_permission("device.manage"))):
    device = db.get(PlaybackDevice, device_id)
    if device is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Gerät nicht gefunden"}})
    plain = secrets.token_urlsafe(32)
    device.device_token_hash = hash_token(plain)
    store_device_token(db, device_id, plain)  # encrypted in DB so it survives container restarts
    audit.log_action(db, "device_token_rotate", {"device_id": device_id}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True, "device_token": plain}  # shown exactly once (ANF-080)
