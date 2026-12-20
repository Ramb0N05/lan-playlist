"""Audit log service (ANF-130..134).

Every action type listed in ANF-130 is written as one row; the revertible
subset is defined in REVERTIBLE_ACTIONS (ANF-131). Reverts never delete or
overwrite rows: the original entry is marked reverted and the compensating
action is logged as a new entry with revert_of_id set (ANF-132, ANF-134).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.orm import Session

logger = logging.getLogger("lan-playlist.audit")

from ..models import AuditLog
from ..timeutil import utcnow_iso

# ANF-130: all action types
ACTIONS = {
    "song_add", "song_remove", "song_add_override", "song_remove_override",
    "song_hard_delete",  # S1: admin permanently deleted a removed (ENTFERNT) song
    "reorder", "song_assign", "song_unassign", "budget_correction",
    "bonus_grant", "gaming_session_confirmed", "config_change",
    "event_status_change", "login", "login_failed", "login_disabled_change",
    "lockdown_change", "device_token_rotate", "playback_command", "revert",
    "playlist_shuffle",  # MOD-399 (D-089)
    "logs_clear",  # D-451: admin cleared a log store (backend/daemon/audit)
    "waveform_invalidate",  # D-487: admin marked a song's stored waveform for re-recording
    "play_stats_clear",  # D-601: admin cleared all play counters of the active event
    # PLG-ANF-002/008/009: plugin admin actions (upload, update, uninstall, push)
    "plugin_upload", "plugin_update", "plugin_uninstall", "plugin_push",
}

# ANF-131: revertible subset (implemented as a constant in the backend)
REVERTIBLE_ACTIONS = {
    "song_add", "song_remove", "reorder",
    "budget_correction", "bonus_grant", "song_assign", "song_unassign",
}

# MOD-140: secret redaction - no token/secret/password/session value may ever be
# stored in an audit payload, returned by the audit API or written to a log line
_SECRET_KEY_FRAGMENTS = ("token", "secret", "password", "passwd")
_SECRET_KEY_NAMES = ("session", "session_id", "cookie")


def _is_secret_key(key: str) -> bool:
    k = key.lower()
    return any(frag in k for frag in _SECRET_KEY_FRAGMENTS) or k in _SECRET_KEY_NAMES or k.endswith("_session")


def redact_secrets(value):
    """Deep-copy with secret-looking keys replaced by "***" (MOD-140)."""
    if isinstance(value, dict):
        return {k: ("***" if _is_secret_key(str(k)) else redact_secrets(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_secrets(v) for v in value]
    return value


def log_action(
    db: Session,
    action: str,
    payload: dict[str, Any],
    *,
    actor_user_id: int | None = None,
    spotify_snapshot_id: str | None = None,
    comment: str | None = None,
    revert_of_id: int | None = None,
) -> AuditLog:
    if action not in ACTIONS and action != "revert":
        raise ValueError(f"unknown audit action: {action}")
    payload = redact_secrets(payload)  # MOD-140: redact before storing AND before the log line
    entry = AuditLog(
        ts=utcnow_iso(),
        actor_user_id=actor_user_id,
        action=action,
        payload_json=json.dumps(payload, ensure_ascii=False),
        spotify_snapshot_id=spotify_snapshot_id,
        comment=comment,
        revert_of_id=revert_of_id,
    )
    db.add(entry)
    db.flush()
    logger.info("audit action=%s actor=%s payload=%s", action, actor_user_id, json.dumps(payload, ensure_ascii=False)[:500])
    return entry


def is_revertible(entry: AuditLog) -> bool:
    return entry.action in REVERTIBLE_ACTIONS and not entry.reverted


def is_override_entry(entry: AuditLog) -> bool:
    """T4: uniform server-side definition of an override entry - the action ends
    on "_override" OR a comment is set OR the payload carries non-empty
    overridden_steps."""
    if entry.action.endswith("_override"):
        return True
    if entry.comment is not None:
        return True
    try:
        payload = json.loads(entry.payload_json)
    except Exception:
        return False
    return bool(payload.get("overridden_steps"))


def mark_reverted(db: Session, entry: AuditLog, by_user_id: int | None) -> None:
    entry.reverted = 1
    entry.reverted_by = by_user_id
    db.flush()
