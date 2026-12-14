"""Audit log and revert matrix tests (ANF-130..134)."""

import json

import pytest
from sqlalchemy import select

from app.models import AuditLog
from app.services import audit


def test_all_action_types_loggable(db):
    for action in audit.ACTIONS:
        entry = audit.log_action(db, action, {"k": "v"}, actor_user_id=None)
        assert entry.id is not None
        assert json.loads(entry.payload_json) == {"k": "v"}
    db.commit()


def test_unknown_action_rejected(db):
    with pytest.raises(ValueError):
        audit.log_action(db, "not_an_action", {})


def test_revertible_matrix(db):
    # ANF-131: exactly these types are revertible
    assert audit.REVERTIBLE_ACTIONS == {
        "song_add", "song_remove", "reorder",
        "budget_correction", "bonus_grant", "song_assign", "song_unassign",
    }
    for action in audit.ACTIONS:
        entry = audit.log_action(db, action, {})
        assert audit.is_revertible(entry) == (action in audit.REVERTIBLE_ACTIONS)


def test_revert_marks_original_and_links_counter_entry(db, user):
    original = audit.log_action(db, "budget_correction", {"delta_sec": 300}, actor_user_id=user.id, comment="fix")
    db.commit()
    counter = audit.log_action(db, "revert", {"reverts": original.id}, actor_user_id=user.id, revert_of_id=original.id)
    audit.mark_reverted(db, original, user.id)
    db.commit()
    assert original.reverted == 1
    assert original.reverted_by == user.id
    assert counter.revert_of_id == original.id
    # ANF-134: original row still exists, only marked
    still = db.execute(select(AuditLog).where(AuditLog.id == original.id)).scalar_one()
    assert still.action == "budget_correction"


def test_no_delete_path_exists():
    # ANF-134: no code path deletes audit_log rows - except the explicit D-451 admin
    # clear endpoint (DELETE /api/admin/audit in routes/admin_audit.py, aendert D-431)
    import pathlib

    services = pathlib.Path(__file__).resolve().parent.parent / "app"
    for path in services.rglob("*.py"):
        if path.name == "admin_audit.py":
            continue  # D-451: the only allowed delete of audit_log rows
        text = path.read_text(encoding="utf-8")
        assert "AuditLog).delete" not in text
        assert "delete(AuditLog" not in text
        assert "PlayHistory).delete" not in text


# --- MOD-140: concrete audit payloads + secret redaction everywhere ---


def test_secret_redaction_in_payload_and_log_line(db, caplog):
    import logging

    payload = {
        "device_token": "tok-123",
        "nested": {"access_token": "at-999", "refresh_token": "rt-888", "client_secret": "cs-777"},
        "password": "pw-555",
        "session_id": "sess-444",
        "keep": "value",
        "song_id": 5,
    }
    with caplog.at_level(logging.INFO, logger="lan-playlist.audit"):
        entry = audit.log_action(db, "device_token_rotate", payload, actor_user_id=None)
    stored = json.loads(entry.payload_json)
    assert stored["device_token"] == "***"
    assert stored["nested"] == {"access_token": "***", "refresh_token": "***", "client_secret": "***"}
    assert stored["password"] == "***" and stored["session_id"] == "***"
    assert stored["keep"] == "value" and stored["song_id"] == 5  # non-secret keys untouched
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in ("tok-123", "at-999", "rt-888", "cs-777", "pw-555", "sess-444"):
        assert secret not in log_text  # MOD-140: no secret in any log line


def test_secret_chain_token_rotate_login_playback_command(db, caplog):
    import logging

    from sqlalchemy import select as _select

    with caplog.at_level(logging.INFO, logger="lan-playlist.audit"):
        audit.log_action(db, "device_token_rotate", {"device_id": 1, "device_token": "rotate-me-1"}, actor_user_id=None)
        audit.log_action(db, "login", {"username": "alice", "access_token": "leak-alpha"}, actor_user_id=1)
        audit.log_action(db, "playback_command", {"channel": "daemon", "device_id": 1, "action": "volume", "args": {"percent": 5, "refresh_token": "leak-beta"}}, actor_user_id=1)
    db.commit()
    all_payloads = " ".join(e.payload_json for e in db.execute(_select(AuditLog)).scalars().all())
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in ("rotate-me-1", "leak-alpha", "leak-beta"):
        assert secret not in all_payloads  # payload_json (what the API returns) is clean
        assert secret not in log_text
    # revert keys stay intact after enrichment (revert in admin_audit reads them)
    entry = audit.log_action(db, "song_add", {"event_id": 9, "song_id": 3, "user_id": 1, "title": "T", "artist": "A", "added_by_user_id": 1, "added_by": "alice"})
    payload = json.loads(entry.payload_json)
    assert payload["song_id"] == 3 and payload["event_id"] == 9 and payload["user_id"] == 1
    db.commit()


async def test_song_add_audit_payload_enriched_with_title_artist_user(db, user, event):
    from app.models import AuditLog, EventConfig, display_name_of
    from app.services import playlist

    class FakeSpotify:
        async def add_items(self, *a, **k):
            return {"snapshot_id": "snap"}

        async def get_playlist(self, *a, **k):
            return {"tracks": {"total": 0}, "snapshot_id": "snap"}

        async def get_track(self, track_id, token):
            return {"name": "Titel X", "artists": [{"name": "Künstler Y"}], "duration_ms": 60000, "album": {"images": []}}

    song = await playlist.add_song(db, FakeSpotify(), event, db.get(EventConfig, event.id), "a" * 22, "tok", user=user)
    db.commit()
    entry = db.execute(_select_all_latest()).scalars().first()
    payload = json.loads(entry.payload_json)
    assert entry.action == "song_add"
    assert payload["title"] == "Titel X" and payload["artist"] == "Künstler Y"  # MOD-140: title/artist
    assert payload["added_by_user_id"] == user.id and payload["added_by"] == display_name_of(user)  # MOD-140: user mapping
    assert payload["song_id"] == song.id and payload["event_id"] == event.id  # revert keys intact


def _select_all_latest():
    from sqlalchemy import select

    from app.models import AuditLog

    return select(AuditLog).order_by(AuditLog.id.desc())


# --- T4: override entries (action *_override / comment / overridden_steps) ---


# --- C6: revertible query parameter on GET /api/admin/audit ---


def test_c6_revertible_filter(db, user):
    from app.routes.admin_audit import list_audit

    e_add = audit.log_action(db, "song_add", {"song_id": 1}, actor_user_id=user.id)
    e_login = audit.log_action(db, "login", {"username": "alice"}, actor_user_id=user.id)
    e_cfg = audit.log_action(db, "config_change", {"key": "k", "old_value": 0, "new_value": 1}, actor_user_id=user.id)
    db.commit()
    # revertible=true -> only revertible entries
    res = list_audit(revertible=True, db=db, admin=user)
    ids = [e["id"] for e in res["entries"]]
    assert e_add.id in ids and e_login.id not in ids and e_cfg.id not in ids
    # combination with action
    assert list_audit(action="login", revertible=True, db=db, admin=user)["entries"] == []
    assert [e["id"] for e in list_audit(action="song_add", revertible=True, db=db, admin=user)["entries"]] == [e_add.id]
    # combination with user and from
    assert [e["id"] for e in list_audit(user=user.id, revertible=True, db=db, admin=user)["entries"]] == [e_add.id]
    other = audit.log_action(db, "bonus_grant", {"user_id": 999}, actor_user_id=999)
    db.commit()
    assert [e["id"] for e in list_audit(user=999, revertible=True, db=db, admin=user)["entries"]] == [other.id]
    # unfiltered still returns everything; override and revertible are independent sets
    assert len(list_audit(db=db, admin=user)["entries"]) == 4
    assert [e["id"] for e in list_audit(revertible=True, override=True, db=db, admin=user)["entries"]] == []
    # a reverted entry is no longer revertible
    audit.mark_reverted(db, e_add, user.id)
    db.commit()
    assert e_add.id not in [e["id"] for e in list_audit(revertible=True, db=db, admin=user)["entries"]]


def test_is_override_entry_definition(db):
    plain = audit.log_action(db, "song_add", {"x": 1})
    by_action = audit.log_action(db, "song_remove_override", {"x": 1})
    by_comment = audit.log_action(db, "config_change", {"x": 1}, comment="Notiz")
    by_steps = audit.log_action(db, "song_add", {"overridden_steps": ["budget"]})
    empty_steps = audit.log_action(db, "song_add", {"overridden_steps": []})
    db.commit()
    assert not audit.is_override_entry(plain)
    assert audit.is_override_entry(by_action)
    assert audit.is_override_entry(by_comment)
    assert audit.is_override_entry(by_steps)
    assert not audit.is_override_entry(empty_steps)


async def test_remove_song_with_override_comment_logs_song_remove_override(db, user, event):
    from datetime import datetime, timezone

    from app.models import Song
    from app.services import playlist
    from app.timeutil import to_iso

    class FakeSpotify:
        async def get_playlist(self, *a, **k):
            return {"snapshot_id": "s1"}

        async def remove_items(self, *a, **k):
            return {"snapshot_id": "s2"}

    now = to_iso(datetime.now(timezone.utc))
    song = Song(event_id=event.id, spotify_track_id="z" * 22, title="T", artist="A", duration_ms=1000,
                added_by_user_id=None, added_at=now, position_in_playlist=1)
    db.add(song)
    db.commit()
    await playlist.remove_song_async(db, FakeSpotify(), event, song, "tok", actor=user, override_comment="manuell entfernt")
    entry = db.execute(select(AuditLog).order_by(AuditLog.id.desc())).scalars().first()
    assert entry.action == "song_remove_override"  # T4: not song_remove when a comment is given
    assert entry.comment == "manuell entfernt"
    assert audit.is_override_entry(entry)
    db.commit()
    # without a comment the action stays song_remove and is no override
    song2 = Song(event_id=event.id, spotify_track_id="y" * 22, title="T2", artist="A", duration_ms=1000,
                added_by_user_id=None, added_at=now, position_in_playlist=1)
    db.add(song2)
    db.commit()
    await playlist.remove_song_async(db, FakeSpotify(), event, song2, "tok", actor=user)
    entry2 = db.execute(select(AuditLog).order_by(AuditLog.id.desc())).scalars().first()
    assert entry2.action == "song_remove"
    assert not audit.is_override_entry(entry2)
    db.commit()


async def test_b4_revert_song_assign_refunds_the_charged_day(db, user, event):
    """B4: assign on day 2 charges the day-2 state; reverting the assign refunds
    exactly that day-2 state (payload day_index), the day-1 state stays untouched."""
    from datetime import datetime, timezone

    from app.models import AppSetting, EventConfig, Song
    from app.routes.admin_audit import revert_entry
    from app.services import budget
    from app.services.playlist import assign_song
    from app.timeutil import to_iso

    cfg = db.get(EventConfig, event.id)
    db.add(AppSetting(key=f"sunrise_applied_{event.id}", value="2"))  # day 2 active
    song = Song(event_id=event.id, spotify_track_id="t9", title="T9", artist="A9", duration_ms=180000,
                added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=1)
    db.add(song)
    s1 = budget.ensure_state(db, event, cfg, user.id, 1)
    s1.budget_remaining_sec = 111
    db.commit()
    await assign_song(db, None, event, cfg, song, user.id, "", user)
    s2 = budget.get_state(db, event.id, user.id, 2)
    assert s2 is not None and s2.budget_remaining_sec == 5 * 60 - 180  # following-days budget minus song
    assign_entry = db.execute(select(AuditLog).where(AuditLog.action == "song_assign")).scalar_one()
    payload = json.loads(assign_entry.payload_json)
    assert payload["day_index"] == 2
    await revert_entry(assign_entry.id, db=db, admin=user)
    assert budget.get_state(db, event.id, user.id, 2).budget_remaining_sec == 5 * 60, "day-2 state must be refunded"
    assert budget.get_state(db, event.id, user.id, 1).budget_remaining_sec == 111, "day-1 state must stay unchanged"
    assert song.added_by_user_id is None
