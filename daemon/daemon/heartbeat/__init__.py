"""Heartbeat to the app at an adaptive interval (ANF-107, NFR-006).

POST /api/device/heartbeat with Bearer device token. The payload is split:
light beats carry only spotify_process_status and playback; the heavy fields
(audio_devices, default_device, listener_address) are sent every 30th beat,
on listener-address change, or when the backend answers HTTP 409 with code
"heavy_payload_requested". State changes (playing/title/artist) trigger an
immediate extra beat, throttled to at most one beat per 250 ms.

D-502: the beat interval adapts to the state - 0.5 s while playing AND a
waveform recording is requested, the configured heartbeat_interval_sec
(default 1 s) while playing, 5 s when idle.

D-501: after every control.get_state() with a position the loop sets the capture
anchor (position_ms, monotonic_ts) and invalidates it on playing/track changes,
so the capture thread can interpolate block positions without calling
get_state() per block.

D-538: output latency compensation of the waveform block mapping - the platform
provider (devices.default_output_latency) estimates the current default sink's
latency, the configured surcharge waveform_latency_compensation_ms is added, and
the effective value is applied to the capture (set_output_latency_ms) once at start,
on every default-sink change at a heavy beat, and once per play start.

D-591: communication protocol v2. The backend's waveform_record_requested is now a
structured object {action: start|stop, spotify_track_id, duration_ms, scope:
full|partial, missing_blocks?, warmup: warm|cold, analysis: {features, bpm, key}};
the legacy "mode" string is still accepted (and still sent by the backend in
parallel for one minor version - old daemons keep working). waveform_samples are
sent on EVERY beat while a track plays (no request gate in the daemon anymore; the
backend discards samples without an active session, D-592). Each beat additionally
carries waveform_events - the list of events since the last beat: a position entry
plus track_change/pause/play/shuffle/loop state changes. Downward compatible:
missing fields fall back to the old behavior.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time

import httpx

from ..version import get_version

from .loop import *  # noqa: F401,F403
from .payload import *  # noqa: F401,F403
from .client import *  # noqa: F401,F403
from .client import _http_client  # noqa: F401
from .payload import _safe  # noqa: F401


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


_SUBMODULES = ['client', 'loop', 'payload']
_OWNERS = {'logger': 'loop', '_http_client': 'client', 'send_heartbeat': 'loop', 'heartbeat_loop': 'loop', 'HEAVY_BEAT_EVERY': 'payload', 'MIN_IMMEDIATE_BEAT_GAP_SEC': 'payload', 'HEARTBEAT_RECORDING_SEC': 'payload', 'HEARTBEAT_IDLE_SEC': 'payload', 'lan_ip': 'payload', '_safe': 'payload', 'build_payload': 'payload', 'get_http_client': 'client', 'close_http_client': 'client'}
_sys.modules[__name__].__class__ = _SplitPackage
