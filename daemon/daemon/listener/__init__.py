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

from .. import supervisor
from ..version import get_version

from .app import *  # noqa: F401,F403
from .commands import *  # noqa: F401,F403
from .commands import _apply_waveform_record  # noqa: F401
from .commands import _unsupported_platform  # noqa: F401
from .commands import _open_playlist  # noqa: F401
from .commands import _session_error  # noqa: F401


# --- split-module compat: forward attribute writes to the owning submodule (and any
# sibling sharing a header-imported name) so monkeypatch on the package behaves like on
# the former single module (MOD-D1..D4) ---
import sys as _sys
from types import ModuleType as _MT


class _SplitPackage(_MT):
    def __setattr__(self, name, value):
        mod = _OWNERS.get(name)
        targets = []
        if mod is not None:
            targets.append(_sys.modules.get(__name__ + "." + mod))
        for _m in _SUBMODULES:
            _full = _sys.modules.get(__name__ + "." + _m)
            if _full is not None and name in vars(_full):
                targets.append(_full)
        for _t in targets:
            if _t is not None:
                object.__setattr__(_t, name, value)
        super().__setattr__(name, value)


_SUBMODULES = ['app', 'commands']
_OWNERS = {'logger': 'app', 'create_listener': 'app', 'ALLOWED_COMMANDS': 'commands', '_apply_waveform_record': 'commands', '_unsupported_platform': 'commands', '_open_playlist': 'commands', '_session_error': 'commands'}
_sys.modules[__name__].__class__ = _SplitPackage
