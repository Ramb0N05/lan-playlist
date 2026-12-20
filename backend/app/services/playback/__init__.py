"""Playback control: Web API channel and Daemon channel (ANF-076..079, ANF-106, ANF-109)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import AppSetting, Event, EventConfig, PlaybackDevice, Song, SpotifyAccount, TrackCache, User, display_name_of
from ...spotify.links import parse_playlist_id
from ...timeutil import parse_iso, utcnow_iso
from .. import audit

from .tokens import *  # noqa: F401,F403
from .daemon_client import *  # noqa: F401,F403
from .matching import *  # noqa: F401,F403
from .current_state import *  # noqa: F401,F403
from .tokens import _token_cipher_key  # noqa: F401
from .tokens import _xor_crypt  # noqa: F401
from .tokens import _xor_decrypt  # noqa: F401
from .tokens import _runtime_tokens  # noqa: F401
from .daemon_client import _daemon_http_client  # noqa: F401
from .daemon_client import _daemon_http_client_loop  # noqa: F401
from .daemon_client import _get_daemon_client  # noqa: F401
from .matching import _norm_text  # noqa: F401
from .matching import _artist_chain  # noqa: F401
from .matching import _artist_matches  # noqa: F401
from .current_state import _track_in_event_queue  # noqa: F401
from .current_state import _event_song_by_track_id  # noqa: F401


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


_SUBMODULES = ['current_state', 'daemon_client', 'matching', 'tokens']
_OWNERS = {'hash_token': 'tokens', '_token_cipher_key': 'tokens', '_xor_crypt': 'tokens', '_xor_decrypt': 'tokens', 'store_device_token': 'tokens', 'get_runtime_token': 'tokens', 'get_account_token': 'tokens', 'get_valid_token': 'tokens', '_runtime_tokens': 'tokens', 'remember_device_token': 'tokens', 'daemon_freshness_threshold_sec': 'tokens', 'webapi_action': 'daemon_client', '_daemon_http_client': 'daemon_client', '_daemon_http_client_loop': 'daemon_client', '_get_daemon_client': 'daemon_client', 'daemon_action': 'daemon_client', '_norm_text': 'matching', '_artist_chain': 'matching', '_artist_matches': 'matching', 'match_daemon_track': 'matching', 'match_cache_track': 'matching', 'resolve_track_db': 'matching', 'build_current_playback_state': 'current_state', 'backfill_cover_300': 'current_state', 'backfill_cover_urls': 'current_state', 'TRACK_KEY_FORBIDDEN': 'current_state', 'backfill_audio_features': 'current_state', 'track_key_of': 'current_state', 'resolve_current_track': 'current_state', '_track_in_event_queue': 'current_state', '_event_song_by_track_id': 'current_state', 'compute_queue_state': 'current_state', 'get_monitoring_status': 'current_state'}
_sys.modules[__name__].__class__ = _SplitPackage
