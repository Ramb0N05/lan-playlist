"""Scheduler jobs (section 4): sunrise resets, event window, watchdog, session cleanup.

All jobs are plain functions taking an explicit `now` so tests can run them
with a mocked clock (step 10 simulation: scheduler resets with mocked time).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...models import (
    AppSetting,
    Event,
    EventConfig,
    PlayHistory,
    PlaybackDevice,
    Song,
    SpotifyAccount,
    SunriseTime,
)
from ...services import audit, budget, reset_time
from ...spotify.client import QuotaActiveError, QuotaExceededError, ThrottleActiveError
from ...timeutil import parse_iso, to_iso, utcnow_iso

from .watchdog import *  # noqa: F401,F403
from .resets import *  # noqa: F401,F403
from .record_push import *  # noqa: F401,F403
from .event_window import *  # noqa: F401,F403
from .volume_schedule import *  # noqa: F401,F403
from .watchdog import _watchdog_trigger_lock  # noqa: F401
from .watchdog import _watchdog_trigger_enabled  # noqa: F401
from .watchdog import _shuffle_disable_lock  # noqa: F401
from .watchdog import _shuffle_disable_enabled  # noqa: F401
from .watchdog import _desync_b_expected  # noqa: F401
from .watchdog import _desync_b_prev_track  # noqa: F401
from .watchdog import _desync_b_reset  # noqa: F401
from .watchdog import _expected_next_track  # noqa: F401
from .watchdog import _shuffle_disable_foreign_gate  # noqa: F401
from .watchdog import _fresh_daemon_playback  # noqa: F401
from .watchdog import _watchdog_snapshot  # noqa: F401
from .watchdog import _raw_queue_state  # noqa: F401
from .watchdog import _evaluate_playlist_sync  # noqa: F401
from .watchdog import _maybe_auto_disable_shuffle  # noqa: F401
from .watchdog import _store_watchdog_last  # noqa: F401
from .resets import _get_setting  # noqa: F401
from .resets import _set_setting  # noqa: F401
from .resets import _clear_sync_pending_commit  # noqa: F401
from .resets import _initial_sync_done_commit  # noqa: F401
from .record_push import _waveform_trigger_enabled  # noqa: F401
from .record_push import _waveform_fetch_task  # noqa: F401
from .record_push import _record_push_lock  # noqa: F401
from .record_push import _main_loop  # noqa: F401
from .record_push import _RUN_BG_MAIN_LOOP_WAIT_SEC  # noqa: F401
from .record_push import _run_bg  # noqa: F401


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


_SUBMODULES = ['event_window', 'record_push', 'resets', 'volume_schedule', 'watchdog']
_OWNERS = {'logger': 'watchdog', '_watchdog_trigger_lock': 'watchdog', '_watchdog_trigger_enabled': 'watchdog', '_shuffle_disable_lock': 'watchdog', '_shuffle_disable_enabled': 'watchdog', 'SHUFFLE_DISABLE_RETRY_SEC': 'watchdog', '_desync_b_expected': 'watchdog', '_desync_b_prev_track': 'watchdog', '_desync_b_reset': 'watchdog', '_expected_next_track': 'watchdog', 'request_watchdog_tick': 'watchdog', 'shuffle_disable_due': 'watchdog', '_shuffle_disable_foreign_gate': 'watchdog', 'request_shuffle_disable': 'watchdog', '_fresh_daemon_playback': 'watchdog', '_watchdog_snapshot': 'watchdog', '_raw_queue_state': 'watchdog', '_evaluate_playlist_sync': 'watchdog', 'disable_active_shuffle': 'watchdog', '_maybe_auto_disable_shuffle': 'watchdog', 'record_play_observation': 'watchdog', 'record_daemon_play_seconds': 'watchdog', 'play_confirmation': 'watchdog', '_store_watchdog_last': 'watchdog', 'watchdog_tick': 'watchdog', 'cleanup_sessions': 'watchdog', 'SUNRISE_HORIZON_DAYS': 'resets', 'RESET_RECALC_INTERVAL_SEC': 'resets', '_get_setting': 'resets', '_set_setting': 'resets', 'ensure_sunrise_times': 'resets', 'apply_due_resets': 'resets', '_clear_sync_pending_commit': 'resets', '_initial_sync_done_commit': 'resets', '_waveform_trigger_enabled': 'record_push', 'maybe_schedule_waveform_fetch': 'record_push', '_waveform_fetch_task': 'record_push', '_record_push_lock': 'record_push', '_main_loop': 'record_push', 'set_main_loop': 'record_push', 'main_loop': 'record_push', 'main_loop_running': 'record_push', '_RUN_BG_MAIN_LOOP_WAIT_SEC': 'record_push', '_run_bg': 'record_push', 'request_waveform_record_push': 'record_push', 'finish_elapsed_events': 'event_window', 'apply_scheduled_volume': 'volume_schedule'}
_sys.modules[__name__].__class__ = _SplitPackage
