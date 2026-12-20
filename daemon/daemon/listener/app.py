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
open_playlist (args {"playlist_uri": "spotify:playlist:{id}",
"context_track_uri": "spotify:track:{first}?context=spotify:playlist:{id}"} - MOD-370: no Web API),
client_start (args {"playlist_uri": ...}), client_restart,
list_devices (response: device array with default marking),
set_device (args {"device_id": "..."}),
next (no args; MPRIS Next on Linux, media key on Windows),
set_shuffle (args {"state": bool}; MPRIS Shuffle on Linux, unsupported_platform on Windows),
set_loop (args {"mode": "off"|"track"|"playlist"}; MPRIS LoopStatus on Linux,
unsupported_platform on Windows),
plugin_control (PLG-ANF-008, args {"action": "enable"|"disable"|"uninstall"|"list"|"reload"|"load"|"config",
"plugin_id": "...", "approve_unsigned"?: bool, "config"?: dict} - plugin host control surface; action
"config" (PLG-ANF-013) stores a per-plugin config override in the daemon state.json; plugin-registered
commands from the listener.command hook are dispatched as well).
"""

from __future__ import annotations

import hashlib
import logging
import sys
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Header, Request, UploadFile

from .auth import make_authorizer

from .. import supervisor
from ..version import get_version

from .auth import *  # sibling (split module)
from .commands import *  # sibling (split module)
from .plugin_upload import *  # sibling (split module)
from .commands import _apply_waveform_record  # cross-ref (split fix)
from .commands import _unsupported_platform  # cross-ref (split fix)
from .commands import _session_error  # cross-ref (split fix)

logger = logging.getLogger(__name__)


def create_listener(config, control, devices, capture=None, plugin_host=None) -> FastAPI:
    """Build the listener app; control/devices are the platform modules.
    D-516: capture is the WaveformCapture the waveform_record command drives.
    PLG-ANF-008: plugin_host is the PluginHost; it provides the plugin_control command,
    plugin-registered listener.command hooks and the POST /plugins/upload endpoint."""
    app = FastAPI(title="lan-playlist-daemon-listener", version=get_version())
    token_hash = hashlib.sha256(config.device_token.encode()).hexdigest()

    _authorized = make_authorizer(token_hash)
    @app.post("/command")
    async def command(payload: dict, request: Request, x_device_token: str | None = Header(default=None)):
        _authorized(request, x_device_token)
        cmd = payload.get("command")
        args: dict[str, Any] = payload.get("args") or {}
        # PLG-ANF-003: the whitelist is the core set plus commands registered by plugins
        plugin_commands = set(plugin_host.commands) if plugin_host is not None else set()
        if cmd not in ALLOWED_COMMANDS and cmd not in plugin_commands:
            return {"ok": False, "error": {"code": "unknown_command", "message": f"unknown command: {cmd}"}}
        try:
            if cmd == "play":
                ok = control.play()
            elif cmd == "pause":
                ok = control.pause()
            elif cmd == "next":
                # D-103: MPRIS Next on Linux, media key on Windows; platforms without
                # the method get the defined unsupported_platform error
                fn = getattr(control, "next", None)
                if fn is None:
                    return _unsupported_platform()
                ok = fn()
            elif cmd == "set_shuffle":
                # D-103: args {"state": bool} -> MPRIS Shuffle; Windows: unsupported
                fn = getattr(control, "set_shuffle", None)
                if fn is None:
                    return _unsupported_platform()
                ok = fn(bool(args.get("state", False)))
            elif cmd == "set_loop":
                # D-103: args {"mode": "off"|"track"|"playlist"} -> MPRIS LoopStatus
                fn = getattr(control, "set_loop", None)
                if fn is None:
                    return _unsupported_platform()
                ok = fn(str(args.get("mode", "off")))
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
                # MOD-370: context_track_uri (first playlist track + ?context=) enables the
                # OpenUri track-context start; the frontend still never sends any URI
                ok, err = _open_playlist(config, control, args.get("playlist_uri"), args.get("context_track_uri"))
                if not ok:
                    if err == "no_active_session":
                        return _session_error() or {"ok": False, "error": {"code": "no_active_session", "message": "Keine aktive grafische Sitzung - Client wird nicht gestartet"}}
                    messages = {
                        "no_uri": "Keine Playlist-URI übergeben",
                        "open_uri_failed": "Playlist konnte nicht am Client gestartet werden (MPRIS OpenUri fehlgeschlagen)",
                    }
                    return {"ok": False, "error": {"code": err or "command_failed", "message": messages.get(err or "", "open_playlist fehlgeschlagen")}}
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
            elif cmd == "waveform_record":
                # D-516/D-591: proactive record push from the backend (fire-and-forget from the
                # heartbeat handler); the heartbeat field stays as refresh/fallback. Args are the
                # v2 request object (action/scope/missing_blocks/...); the legacy "mode" string is
                # still accepted.
                if not _apply_waveform_record(capture, args):
                    return {"ok": False, "error": {"code": "no_capture", "message": "Kein Waveform-Capture verfügbar"}}
                return {"ok": True, "state": {"waveform_record": {"spotify_track_id": args.get("spotify_track_id"), "action": args.get("action", "start"), "scope": args.get("scope", "partial" if args.get("mode") == "partial_refetch" else "full"), "mode": args.get("mode")}}}
            elif cmd == "get_state":
                # B3: read-only, immediate (no beat interval) - control.get_state() only
                state = control.get_state() if hasattr(control, "get_state") else {}
                return {"ok": True, "state": state}
            elif cmd == "list_devices":
                return {"ok": True, "state": {"devices": devices.list_devices()}}
            elif cmd == "set_device":
                ok = devices.set_default_device(str(args.get("device_id", "")))
                if ok:
                    # MOD-352: include the refreshed device list so the backend can
                    # update audio_devices/default_device ("(Standard)" marker) at once
                    state = control.get_state() if hasattr(control, "get_state") else {}
                    return {"ok": True, "state": {**state, "devices": devices.list_devices()}}
            elif cmd == "plugin_control":
                # PLG-ANF-008: plugin host control surface (enable/disable/uninstall/list/reload/load)
                if plugin_host is None:
                    return {"ok": False, "error": {"code": "plugins_disabled", "message": "Plugin-Host ist deaktiviert"}}
                try:
                    return plugin_host.control(
                        str(args.get("action", "")),
                        args.get("plugin_id"),
                        approve_unsigned=bool(args.get("approve_unsigned", False)),
                        config=args.get("config"),
                    )
                except Exception as exc:
                    code = getattr(exc, "code", "command_failed")
                    return {"ok": False, "error": {"code": code, "message": str(exc)}}
            elif plugin_host is not None and cmd in plugin_commands:
                # PLG-ANF-003: command registered by a plugin via the listener.command hook
                result = plugin_host.dispatch_command(cmd, args)
                if result is not None:
                    return result
                ok = False
            else:
                ok = False
            state = control.get_state() if hasattr(control, "get_state") else {}
            return {"ok": bool(ok), "state": state}
        except Exception as exc:
            logger.exception("command %s failed", cmd)
            return {"ok": False, "error": {"code": "command_failed", "message": str(exc)}}

    register_plugin_upload(app, plugin_host, _authorized)

    @app.get("/health")
    async def health():
        return {"ok": True, "platform": sys.platform}

    return app

