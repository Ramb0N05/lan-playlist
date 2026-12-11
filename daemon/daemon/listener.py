"""Daemon command listener (ANF-106).

Small HTTP server bound to the LAN interface on a configurable port; it
never polls the app - all commands arrive here authenticated with the
X-Device-Token header.

Command protocol (JSON over HTTP, also documented in README):

  POST /command  {"command": "play", "args": {...}}
  -> {"ok": true, "state": {...}}  or  {"ok": false, "error": {...}}

Commands: play, pause, volume (args {"percent": 0-100}, Spotify stream axis:
pactl sink-input on Linux, per-app CoreAudio session on Windows),
device_volume (args {"percent": 0-100}, default output device axis:
pactl set-sink-volume of the default sink on Linux, IAudioEndpointVolume of
the default render endpoint on Windows),
get_volume / get_device_volume (read-only, no args; response
{"ok": true, "state": {"percent": 0-100}} - MOD-350, never sets anything),
open_playlist (args {"playlist_uri": "spotify:playlist:{id}"}),
client_start (args {"playlist_uri": ...}), client_restart,
list_devices (response: device array with default marking),
set_device (args {"device_id": "..."}).
"""

from __future__ import annotations

import hashlib
import logging
import sys
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request

from . import supervisor
from .version import get_version

logger = logging.getLogger(__name__)

ALLOWED_COMMANDS = {
    "play", "pause", "volume", "device_volume", "get_volume", "get_device_volume",
    "open_playlist", "client_start", "client_restart", "list_devices", "set_device",
}


def _open_playlist(config, uri: str | None) -> bool:
    """Open the playlist in the running Spotify client (URI is handled by the
    existing process), or start the client with the URI if it is not running."""
    import subprocess

    if not uri:
        return False
    if supervisor.spotify_running():
        exe = config.spotify_executable_path or "spotify"
        # MOD-050: the URI handler must reach the session bus of the active session
        env = None
        if sys.platform != "win32":
            from . import session

            env = session.active_graphical_session_env()
        try:
            subprocess.Popen([exe, uri], close_fds=True, env=env)
            return True
        except OSError:
            return False
    return supervisor.start_client(config.spotify_executable_path, uri)


def _session_error() -> dict | None:
    """MOD-050: map supervisor.last_start_error to a listener error payload."""
    if supervisor.last_start_error == "no_active_session":
        return {"ok": False, "error": {"code": "no_active_session", "message": "Keine aktive grafische Sitzung - Client wird nicht gestartet"}}
    return None


def create_listener(config, control, devices) -> FastAPI:
    """Build the listener app; control/devices are the platform modules."""
    app = FastAPI(title="lan-playlist-daemon-listener", version=get_version())
    token_hash = hashlib.sha256(config.device_token.encode()).hexdigest()

    def _authorized(request: Request, x_device_token: str | None) -> None:
        if not x_device_token or hashlib.sha256(x_device_token.encode()).hexdigest() != token_hash:
            raise HTTPException(401, {"ok": False, "error": {"code": "unauthorized", "message": "invalid device token (ANF-106)"}})

    @app.post("/command")
    async def command(payload: dict, request: Request, x_device_token: str | None = Header(default=None)):
        _authorized(request, x_device_token)
        cmd = payload.get("command")
        args: dict[str, Any] = payload.get("args") or {}
        if cmd not in ALLOWED_COMMANDS:
            return {"ok": False, "error": {"code": "unknown_command", "message": f"unknown command: {cmd}"}}
        try:
            if cmd == "play":
                ok = control.play()
            elif cmd == "pause":
                ok = control.pause()
            elif cmd in ("volume", "device_volume"):
                fn = control.set_volume if cmd == "volume" else control.set_device_volume
                result = fn(int(args.get("percent", 50)))
                if isinstance(result, dict):
                    # MOD-120/MOD-310 (Linux): {"ok": ..., "error": {"code": "no_audio_server"|"no_sink_input"|...}}
                    ok = bool(result.get("ok"))
                    if not ok:
                        return {"ok": False, "error": result.get("error") or {"code": "command_failed", "message": f"{cmd} failed"}, "state": control.get_state() if hasattr(control, "get_state") else {}}
                else:
                    ok = bool(result)
            elif cmd == "open_playlist":
                uri = args.get("playlist_uri")
                ok = _open_playlist(config, uri)
                if not ok and supervisor.last_start_error:
                    return _session_error() or {"ok": False, "error": {"code": "command_failed", "message": "open_playlist failed"}}
                if ok:
                    import time as _time

                    _time.sleep(2)  # give the client time to load the playlist view
                    control.play()  # ANF-102: :play suffix unreliable for playlists -> MPRIS/Media-Key Play after
            elif cmd == "client_start":
                ok = supervisor.start_client(config.spotify_executable_path, args.get("playlist_uri"))
                if not ok and supervisor.last_start_error:
                    return _session_error() or {"ok": False, "error": {"code": "command_failed", "message": "client_start failed"}}
            elif cmd == "client_restart":
                ok = supervisor.restart_client(config.spotify_executable_path, args.get("playlist_uri"))
                if not ok and supervisor.last_start_error:
                    return _session_error() or {"ok": False, "error": {"code": "command_failed", "message": "client_restart failed"}}
            elif cmd in ("get_volume", "get_device_volume"):
                # MOD-350: read-only current volume (no set); normalize to state.percent
                fn = control.get_volume if cmd == "get_volume" else control.get_device_volume
                result = fn()
                if isinstance(result, dict) and result.get("ok") and "percent" in result:
                    return {"ok": True, "state": {"percent": result["percent"]}}
                return result if isinstance(result, dict) else {"ok": True, "state": {"percent": result}}
            elif cmd == "list_devices":
                return {"ok": True, "state": {"devices": devices.list_devices()}}
            elif cmd == "set_device":
                ok = devices.set_default_device(str(args.get("device_id", "")))
                if ok:
                    # MOD-352: include the refreshed device list so the backend can
                    # update audio_devices/default_device ("(Standard)" marker) at once
                    state = control.get_state() if hasattr(control, "get_state") else {}
                    return {"ok": True, "state": {**state, "devices": devices.list_devices()}}
            else:
                ok = False
            state = control.get_state() if hasattr(control, "get_state") else {}
            return {"ok": bool(ok), "state": state}
        except Exception as exc:
            logger.exception("command %s failed", cmd)
            return {"ok": False, "error": {"code": "command_failed", "message": str(exc)}}

    @app.get("/health")
    async def health():
        return {"ok": True, "platform": sys.platform}

    return app
