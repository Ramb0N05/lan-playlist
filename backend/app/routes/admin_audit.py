"""Audit log view, filters and revert (ANF-082, ANF-130..134). Admin only."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import require_permission
from ..db import get_db
from ..models import AuditLog, Event, Song, User, UserEventState, display_name_of
from ..services import audit, budget
from ..services.playlist import _current_day_index, remove_song_async, song_played
from ..spotify.client import SpotifyClient
from ..timeutil import parse_iso

router = APIRouter(prefix="/api/admin/audit", tags=["admin-audit"])


@router.get("")
def list_audit(
    user: int | None = None,
    action: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
    override: bool | None = None,
    revertible: bool | None = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("logs.audit.view")),  # B5: renamed from audit.view
):
    stmt = select(AuditLog)
    if user is not None:
        stmt = stmt.where(AuditLog.actor_user_id == user)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if from_ts:
        stmt = stmt.where(AuditLog.ts >= parse_iso(from_ts).isoformat())
    if to_ts:
        stmt = stmt.where(AuditLog.ts <= parse_iso(to_ts).isoformat())
    entries = db.execute(stmt.order_by(AuditLog.ts.desc(), AuditLog.id.desc())).scalars().all()
    # T4: override=true -> only override entries (action *_override, comment set
    # or non-empty overridden_steps in the payload)
    if override:
        entries = [e for e in entries if audit.is_override_entry(e)]
    # C6: revertible=true -> only entries with a revert function (independent of the
    # override set; one entry can be both)
    if revertible:
        entries = [e for e in entries if audit.is_revertible(e)]
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    return {
        "entries": [
            {
                "id": e.id, "ts": e.ts, "actor": users.get(e.actor_user_id) if e.actor_user_id else "System",
                "action": e.action, "payload": json.loads(e.payload_json), "comment": e.comment,
                "spotify_snapshot_id": e.spotify_snapshot_id,
                "reverted": bool(e.reverted), "revert_of_id": e.revert_of_id,
                "revertible": audit.is_revertible(e),
                "is_override": audit.is_override_entry(e),  # T4
            }
            for e in entries
        ],
        # T4: the action filter options come from the backend ACTIONS definition
        "actions": sorted(audit.ACTIONS),
    }


@router.delete("")
def clear_audit(db: Session = Depends(get_db), admin: User = Depends(require_permission("logs.audit.view"))):  # D-451 (aendert D-431)
    """D-451: delete ALL audit entries (admin action "Leeren"); the clearing itself is
    audit-logged first (aendert D-431: Audit-Einträge sind ab jetzt per Admin-Aktion löschbar)."""
    from sqlalchemy import delete as sa_delete

    count = db.execute(sa_delete(AuditLog)).rowcount or 0
    audit.log_action(db, "logs_clear", {"target": "audit", "deleted": count}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True, "deleted": count}


@router.post("/{entry_id}/revert")
async def revert_entry(entry_id: int, db: Session = Depends(get_db), admin: User = Depends(require_permission("logs.audit.view"))):  # B5
    entry = db.get(AuditLog, entry_id)
    if entry is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Eintrag nicht gefunden"}})
    if not audit.is_revertible(entry):
        raise HTTPException(422, {"error": {"code": "not_revertible", "message": "Dieser Aktionstyp ist nicht revertierbar (ANF-131)"}})
    payload = json.loads(entry.payload_json)

    if entry.action == "budget_correction":
        event = db.get(Event, payload["event_id"])
        state = budget.get_state(db, payload["event_id"], payload["user_id"], payload.get("day_index", 1))
        if state is not None:
            state.budget_remaining_sec = max(0, state.budget_remaining_sec - payload["delta_sec"])
    elif entry.action == "bonus_grant":
        state = budget.get_state(db, payload["event_id"], payload["user_id"], payload.get("day_index", 1))
        if state is not None:
            state.budget_remaining_sec = max(0, state.budget_remaining_sec - payload["bonus_min"] * 60)
            state.bonus_sec = max(0, state.bonus_sec - payload["bonus_min"] * 60)
            state.bonus_claimed = 0
    elif entry.action == "song_add":
        song = db.get(Song, payload.get("song_id"))
        if song is not None:
            event = db.get(Event, song.event_id)
            await remove_song_async(db, SpotifyClient(), event, song, "", actor=admin)
    elif entry.action == "song_assign":
        song = db.get(Song, payload.get("song_id"))
        if song is not None and song.added_by_user_id is not None:
            # B4: refund exactly the state that was charged - the day_index stored in
            # the assign payload; fallback: the current day index at revert time
            event = db.get(Event, song.event_id)
            day_index = payload.get("day_index")
            if day_index is None:
                day_index = _current_day_index(db, event) if event is not None else 1
            state = budget.get_state(db, song.event_id, song.added_by_user_id, day_index)
            if state is not None:
                state.budget_remaining_sec += song.duration_ms // 1000
            song.added_by_user_id = None
    elif entry.action in ("song_remove", "reorder", "song_unassign"):
        pass  # compensating action recorded; full Spotify re-add needs the track URI (best effort)
    counter = audit.log_action(db, "revert", {"reverts": entry_id, "action": entry.action}, actor_user_id=admin.id, revert_of_id=entry.id)
    audit.mark_reverted(db, entry, admin.id)
    db.commit()
    return {"ok": True, "reverted_entry": entry_id, "counter_entry": counter.id}
