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
plugin_control (PLG-ANF-008, args {"action": "enable"|"disable"|"uninstall"|"list"|"reload"|"load",
"plugin_id": "...", "approve_unsigned"?: bool} - plugin host control surface; plugin-registered
commands from the listener.command hook are dispatched as well).
"""

from __future__ import annotations

import hashlib
import logging
import sys
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile

from . import supervisor
from .version import get_version

logger = logging.getLogger(__name__)

ALLOWED_COMMANDS = {
    "play", "pause", "volume", "device_volume", "get_volume", "get_device_volume",
    "open_playlist", "client_start", "client_restart", "list_devices", "set_device",
    # D-103: skip + client shuffle/loop control
    "next", "set_shuffle", "set_loop",
    # D-516/D-591: proactive waveform record push from the backend (args are the v2
    # request object, identical to the heartbeat field waveform_record_requested)
    "waveform_record",
    # PLG-ANF-008: plugin host control (enable/disable/uninstall/list/reload/load)
    "plugin_control",
}


def _apply_waveform_record(capture, args: dict) -> bool:
    """D-516/D-591: apply a pushed waveform_record command - same semantics as the
    waveform_record_requested handling in the heartbeat loop. The args are the v2
    request object {action: start|stop, scope: full|partial, missing_blocks?, ...};
    a legacy args dict with only "mode" is still accepted (mode "partial_refetch" ->
    scope partial). scope partial limits the capture to exactly the missing_blocks
    target set, every other scope/mode captures the whole track; action "stop"
    withdraws the request; otherwise request + start."""
    if capture is None:
        return False
    if args.get("action") == "stop":
        capture.set_requested(False)
        return True
    legacy_partial = args.get("mode") == "partial_refetch"
    if args.get("scope") == "partial" or legacy_partial:
        capture.set_target_blocks(args.get("missing_blocks"))
    else:
        capture.set_target_blocks(None)
    capture.set_requested(True)
    capture.ensure_started()
    return True


def _unsupported_platform() -> dict:
    """D-103 (D-028 pattern): the platform control module has no mechanism for
    this command (e.g. Windows set_shuffle/set_loop) -> defined error."""
    return {"ok": False, "error": {"code": "unsupported_platform", "message": "Auf dieser Plattform nicht unterst\u00fctzt"}}


def _open_playlist(config, control, uri: str | None, context_track_uri: str | None = None) -> tuple[bool, str | None]:
    """MOD-370: start the playlist on the local client without any Web API call.

    Linux fallback chain (research-backed, see spec delta D-065):
      1. MPRIS OpenUri with the playlist's first track as
         `spotify:track:{id}?context=spotify:playlist:{id}` - the client loads the
         track inside the playlist context and playback starts there
         (community.spotify.com 1233569, playerctl issue #29/#278; a bare playlist
         URI in OpenUri only opens the view on many client versions, 1208249).
      2. MPRIS OpenUri with the plain playlist URI, then MPRIS Play.
      3. Cold start: client not running -> start it with the playlist URI as
         argument (existing behavior).
    Windows (best effort): hand the URI to the running client process.
    Returns (ok, error_code); error codes: no_uri, open_uri_failed,
    no_active_session / start_failed (from the start path).
    """
    import subprocess

    if not uri:
        return False, "no_uri"
    if supervisor.spotify_running(config.spotify_executable_path):
        if sys.platform != "win32":
            target = context_track_uri or uri
            if control.open_uri(target):
                time.sleep(2)  # give the client time to switch the playback context
                state = control.get_state() if hasattr(control, "get_state") else {}
                if not state.get("playing"):
                    control.play()  # context is now the playlist -> Play starts it
                logger.info("open_playlist: MPRIS OpenUri succeeded with %s", target)
                return True, None
            logger.warning("open_playlist: MPRIS OpenUri failed for %s (MOD-370)", target)
            if context_track_uri and context_track_uri != uri and control.open_uri(uri):
                time.sleep(2)
                control.play()
                return True, None
            return False, "open_uri_failed"
        exe = config.spotify_executable_path or "spotify"
        try:
            subprocess.Popen([exe, uri], close_fds=True)
            return True, None
        except OSError:
            return False, "open_uri_failed"
    ok = supervisor.start_client(config.spotify_executable_path, uri)
    if not ok:
        return False, supervisor.last_start_error or "start_failed"
    return True, None


def _session_error() -> dict | None:
    """MOD-050: map supervisor.last_start_error to a listener error payload."""
    if supervisor.last_start_error == "no_active_session":
        return {"ok": False, "error": {"code": "no_active_session", "message": "Keine aktive grafische Sitzung - Client wird nicht gestartet"}}
    return None


def create_listener(config, control, devices, capture=None, plugin_host=None) -> FastAPI:
    """Build the listener app; control/devices are the platform modules.
    D-516: capture is the WaveformCapture the waveform_record command drives.
    PLG-ANF-008: plugin_host is the PluginHost; it provides the plugin_control command,
    plugin-registered listener.command hooks and the POST /plugins/upload endpoint."""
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

    @app.post("/plugins/upload")
    async def plugins_upload(request: Request, x_device_token: str | None = Header(default=None), file: UploadFile = File(...)):
        """PLG-ANF-008: multipart plugin package upload from the backend; the zip is
        stored in plugins_dir/incoming and validated + extracted + loaded. Never
        base64 in the heartbeat (RSK-1)."""
        _authorized(request, x_device_token)
        if plugin_host is None or not plugin_host.enabled:
            return {"ok": False, "error": {"code": "plugins_disabled", "message": "Plugin-Host ist deaktiviert"}}
        filename = Path(file.filename or "plugin.zip").name
        if not filename.endswith(".zip"):
            return {"ok": False, "error": {"code": "invalid_package", "message": "nur .zip Pakete erlaubt"}}
        incoming = plugin_host.plugins_dir / "incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        target = incoming / filename
        data = await file.read()
        target.write_bytes(data)
        try:
            spec = plugin_host.load_zip(target, approve_unsigned=bool(request.query_params.get("approve_unsigned")))
        except Exception as exc:
            code = getattr(exc, "code", "invalid_package")
            return {"ok": False, "error": {"code": code, "message": str(exc)}}
        return {"ok": True, "plugin": plugin_host._status_entry(spec.id)}

    @app.get("/health")
    async def health():
        return {"ok": True, "platform": sys.platform}

    return app
