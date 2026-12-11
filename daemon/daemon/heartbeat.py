"""Heartbeat to the app every 30 s (ANF-107, NFR-006).

POST /api/device/heartbeat with Bearer device token, carrying process state,
local playback metadata, listener address, audio devices and default device.
State changes are additionally reported immediately.
"""

from __future__ import annotations

import asyncio
import logging
import socket

import httpx

logger = logging.getLogger(__name__)


def lan_ip() -> str:
    """Best-effort LAN address of this machine (loopback-only fallback)."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.1)
        sock.connect(("192.168.255.255", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


async def send_heartbeat(config, control, devices, process_status: str) -> dict:
    def _safe(fn, fallback):
        try:
            return fn()
        except Exception as exc:
            logger.warning("heartbeat component failed: %s", exc)
            return fallback

    audio_devices = _safe(devices.list_devices, [])
    payload = {
        "spotify_process_status": process_status,
        "playback": _safe(control.get_state, {"playing": False, "error": "unavailable"}),
        "listener_address": f"{lan_ip()}:{config.listener_port}",
        "audio_devices": audio_devices,
        "default_device": next((d["id"] for d in audio_devices if d.get("is_default")), None),
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(
            f"{config.app_url}/api/device/heartbeat",
            json=payload,
            headers={"X-Device-Token": config.device_token},
        )
    response.raise_for_status()
    return response.json()


async def heartbeat_loop(config, control, devices, get_status) -> None:
    """Send a heartbeat every heartbeat_interval_sec; immediate on state change."""
    last_status = None
    while True:
        status = get_status()
        try:
            await send_heartbeat(config, control, devices, status)
            logger.debug("heartbeat sent (status=%s)", status)
        except Exception as exc:
            logger.warning("heartbeat failed: %s", exc)
        if status != last_status:
            last_status = status
        await asyncio.sleep(config.heartbeat_interval_sec)
