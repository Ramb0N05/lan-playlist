"""Heartbeat to the app every heartbeat_interval_sec (default 1 s, ANF-107, NFR-006).

POST /api/device/heartbeat with Bearer device token. The payload is split:
light beats carry only spotify_process_status and playback; the heavy fields
(audio_devices, default_device, listener_address) are sent every 30th beat,
on listener-address change, or when the backend answers HTTP 409 with code
"heavy_payload_requested". State changes (playing/title/artist) trigger an
immediate extra beat, throttled to at most one beat per 250 ms.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time

import httpx

logger = logging.getLogger(__name__)

HEAVY_BEAT_EVERY = 30
MIN_IMMEDIATE_BEAT_GAP_SEC = 0.25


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


def _safe(fn, fallback):
    try:
        return fn()
    except Exception as exc:
        logger.warning("heartbeat component failed: %s", exc)
        return fallback


def build_payload(config, control, devices, process_status: str, include_heavy: bool, playback: dict | None = None, log_entries: list | None = None) -> dict:
    """Light payload always; heavy fields only when include_heavy is set.
    MOD-130: the optional "log" field carries daemon log entries (max 100)."""
    if playback is None:
        playback = _safe(control.get_state, {"playing": False, "error": "unavailable"})
    payload = {
        "spotify_process_status": process_status,
        "playback": playback,
    }
    if log_entries:
        payload["log"] = log_entries
    if include_heavy:
        audio_devices = _safe(devices.list_devices, [])
        payload["listener_address"] = f"{lan_ip()}:{config.listener_port}"
        payload["audio_devices"] = audio_devices
        payload["default_device"] = next((d["id"] for d in audio_devices if d.get("is_default")), None)
    return payload


async def send_heartbeat(
    config,
    control,
    devices,
    process_status: str,
    include_heavy: bool = True,
    playback: dict | None = None,
    log_entries: list | None = None,
) -> dict:
    payload = build_payload(config, control, devices, process_status, include_heavy, playback, log_entries)
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(
            f"{config.app_url}/api/device/heartbeat",
            json=payload,
            headers={"X-Device-Token": config.device_token},
        )
    if response.status_code == 409:
        # backend asks for the heavy payload on the next beat
        try:
            return response.json()
        except Exception:
            return {"error": {"code": "http_409", "message": "HTTP 409"}}
    response.raise_for_status()
    return response.json()


async def heartbeat_loop(config, control, devices, get_status, send=None, sleep=None, monotonic=None, log_buffer=None) -> None:
    """Send a heartbeat every heartbeat_interval_sec; immediate (throttled) extra
    beat on playing/title/artist change. `send`, `sleep` and `monotonic` are
    injectable for tests. MOD-130: when a log_buffer is given, each beat carries
    the daemon log entries since the backend's last log_ack; a "log_ack" in the
    response confirms and deletes them in the buffer."""
    send = send or send_heartbeat
    sleep = sleep or asyncio.sleep
    monotonic = monotonic or time.monotonic
    interval = float(config.heartbeat_interval_sec)
    last_log_ack = 0
    poll = min(interval, MIN_IMMEDIATE_BEAT_GAP_SEC)
    beat_count = 0
    last_sent = monotonic() - interval  # first beat goes out immediately
    last_key = None
    last_listener = None
    heavy_requested = False
    while True:
        now = monotonic()
        status = get_status()
        playback = _safe(control.get_state, {"playing": False, "error": "unavailable"})
        key = (bool(playback.get("playing")), playback.get("title"), playback.get("artist"))
        scheduled = (now - last_sent) >= interval
        immediate = key != last_key and (now - last_sent) >= MIN_IMMEDIATE_BEAT_GAP_SEC
        if scheduled or immediate:
            listener = f"{lan_ip()}:{config.listener_port}"
            include_heavy = beat_count % HEAVY_BEAT_EVERY == 0 or listener != last_listener or heavy_requested
            try:
                log_entries = log_buffer.entries_since(last_log_ack) if log_buffer is not None else None
                if log_entries is not None:
                    result = await send(config, control, devices, status, include_heavy=include_heavy, playback=playback, log_entries=log_entries)
                else:
                    result = await send(config, control, devices, status, include_heavy=include_heavy, playback=playback)
                err_code = (result.get("error") or {}).get("code") if isinstance(result, dict) else None
                heavy_requested = err_code == "heavy_payload_requested"
                if log_buffer is not None and isinstance(result, dict) and isinstance(result.get("log_ack"), int):
                    last_log_ack = result["log_ack"]
                    log_buffer.ack(last_log_ack)  # MOD-130: backend confirmed -> delete locally
                last_sent = monotonic()
                last_key = key
                last_listener = listener
                beat_count += 1
                logger.debug("heartbeat sent (status=%s, heavy=%s)", status, include_heavy)
            except Exception as exc:
                logger.warning("heartbeat failed: %s", exc)
        await sleep(poll)
