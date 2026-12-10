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
    # ANF-134: no code path deletes audit_log rows
    import pathlib

    services = pathlib.Path(__file__).resolve().parent.parent / "app"
    for path in services.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "AuditLog).delete" not in text
        assert "delete(AuditLog" not in text
        assert "PlayHistory).delete" not in text
