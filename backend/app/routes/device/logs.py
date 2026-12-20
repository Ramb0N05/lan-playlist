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

logger = logging.getLogger(__name__)


WAVEFORM_ACK_MODES = ("lazy", "dominant", "replay")


DEFAULT_ACK_MODE = "lazy"


def _waveform_ack_mode() -> str:
    """D-612: the configured ack mode (env WAVEFORM_ACK_MODE, default lazy); an invalid
    value falls back to lazy with a WARNING log (never aborts the heartbeat)."""
    raw = getattr(get_settings(), "waveform_ack_mode", DEFAULT_ACK_MODE)
    mode = str(raw or DEFAULT_ACK_MODE).strip().lower()
    if mode not in WAVEFORM_ACK_MODES:
        logger.warning("invalid WAVEFORM_ACK_MODE %r - falling back to %r", raw, DEFAULT_ACK_MODE)
        return DEFAULT_ACK_MODE
    return mode


_wf_ack_pending: dict[int, dict] = {}

