"""Daemon -> app heartbeat (ANF-107). Bearer auth with device token, no session."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import PlaybackDevice
from ..services.playback import hash_token
from ..timeutil import utcnow_iso

router = APIRouter(prefix="/api/device", tags=["device"])


@router.post("/heartbeat")
def heartbeat(payload: dict, db: Session = Depends(get_db), x_device_token: str | None = Header(default=None)):
    if not x_device_token:
        raise HTTPException(401, {"error": {"code": "no_token", "message": "Device-Token fehlt"}})
    token_hash = hash_token(x_device_token)
    device = db.execute(select(PlaybackDevice).where(PlaybackDevice.device_token_hash == token_hash)).scalar_one_or_none()
    if device is None:
        raise HTTPException(401, {"error": {"code": "bad_token", "message": "Device-Token ungültig (ANF-080)"}})
    if "playback" not in payload:
        raise HTTPException(422, {"error": {"code": "missing_playback", "message": "Heartbeat ohne playback-Feld (leichtes Payload muss playback enthalten)"}})
    device.last_seen = utcnow_iso()
    device.spotify_process_status = payload.get("spotify_process_status")
    # keep-last-known: heavy fields missing from a light beat keep their last values
    previous: dict = {}
    if device.last_report_json:
        try:
            previous = json.loads(device.last_report_json)
        except Exception:
            previous = {}
    merged = {**previous, **payload}
    device.last_report_json = json.dumps(merged, ensure_ascii=False)
    if payload.get("listener_address"):
        device.listener_address = payload["listener_address"]
    db.commit()
    if "audio_devices" not in merged:
        # ask the daemon for the heavy payload on its next beat
        raise HTTPException(409, {"error": {"code": "heavy_payload_requested", "message": "Schweres Payload (audio_devices) anfordern"}})
    return {"ok": True, "server_time": utcnow_iso()}
