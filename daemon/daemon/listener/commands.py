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

from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile

from .. import supervisor
from ..version import get_version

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
    # B3: read-only immediate state (no heartbeat beat interval) - the backend asks for
    # it right after a song_changed heartbeat so the UI switches without delay
    "get_state",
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

