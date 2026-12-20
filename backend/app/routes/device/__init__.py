"""Daemon -> app heartbeat (ANF-107). Bearer auth with device token, no session."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...config import get_settings
from ...db import get_db
from ...models import Event, PlaybackDevice, Song, TrackCache
from ...services import logstore
from ...services.playback import hash_token, match_daemon_track
from ...timeutil import utcnow_iso

router = APIRouter(prefix="/api/device", tags=["device"])


from .heartbeat import *  # noqa: F401,F403
from .logs import *  # noqa: F401,F403
from .waveform import *  # noqa: F401,F403
from .heartbeat import _process_heartbeat_writes  # noqa: F401
from .heartbeat import _HEARTBEAT_BG_WAIT_SEC  # noqa: F401
from .heartbeat import _dispatch_heartbeat_writes  # noqa: F401
from .logs import _waveform_ack_mode  # noqa: F401
from .logs import _wf_ack_pending  # noqa: F401
from .waveform import _last_latency_ms  # noqa: F401
from .waveform import _last_waveform_events  # noqa: F401
from .waveform import _compute_latency_ms  # noqa: F401
from .waveform import _wf_sessions  # noqa: F401
from .waveform import _end_wf_play  # noqa: F401
from .waveform import _track_duration_ms  # noqa: F401


# --- split-module compat: forward attribute writes to the owning submodule (and to any
# sibling submodule sharing a header-imported name, e.g. get_settings) so monkeypatch
# on the package keeps working exactly as with the former single module (MOD-B1..B4) ---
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


_SUBMODULES = ['heartbeat', 'logs', 'waveform']
_OWNERS = {'logger': 'heartbeat', '_process_heartbeat_writes': 'heartbeat', '_HEARTBEAT_BG_WAIT_SEC': 'heartbeat', '_dispatch_heartbeat_writes': 'heartbeat', 'heartbeat': 'heartbeat', 'WAVEFORM_ACK_MODES': 'logs', 'DEFAULT_ACK_MODE': 'logs', '_waveform_ack_mode': 'logs', '_wf_ack_pending': 'logs', 'REPEAT_JUMP_BACK_MS': 'waveform', '_last_latency_ms': 'waveform', 'last_latency_ms': 'waveform', '_last_waveform_events': 'waveform', 'WAVEFORM_EVENTS_KEEP': 'waveform', 'last_waveform_events': 'waveform', '_compute_latency_ms': 'waveform', '_wf_sessions': 'waveform', '_end_wf_play': 'waveform', '_track_duration_ms': 'waveform'}
_sys.modules[__name__].__class__ = _SplitPackage
