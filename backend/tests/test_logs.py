"""MOD-130 tests: log ring buffers, heartbeat log transport (delta + ack +
dedup), admin log endpoints with the logs.*.view permissions."""

import json
import logging
import os
# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")

import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-logs.db"
import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    for _base in (f"/tmp/lan-playlist-test-{_XDIST}-logs.db", f"/tmp/lan-playlist-test-{_XDIST}-logs-logs.db"):
        _p = _pl.Path(f"{_base}{_suffix}")
        if _p.exists():
            _p.unlink()

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import PlaybackDevice, User  # noqa: E402
from app.services import logstore  # noqa: E402
from app.services.playback import hash_token  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


@pytest.fixture()
def api_db():
    for suffix in ("", "-wal", "-shm"):
        p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-logs-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-logs-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    from tests.conftest import seed_roles

    seed_roles(session)
    yield session
    session.close()


@pytest.fixture()
def client(api_db):
    app = create_app()

    def override_get_db():
        yield api_db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture()
def seeded(api_db):
    logstore.reset()
    now = datetime.now(timezone.utc)
    admin = User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now))
    user = User(username="bob", role="user", password_hash=hash_password("bob-password-123"), login_disabled=0, created_at=to_iso(now))
    api_db.add_all([admin, user])
    api_db.add(PlaybackDevice(name="PC", device_token_hash=hash_token("tok"), restart_on_exit=1, created_at=to_iso(now)))
    api_db.commit()
    return {"admin": admin, "user": user}


def _login(client, username, password):
    return client.post("/api/auth/login", json={"username": username, "password": password})


# --- logstore unit tests ---


def test_backend_log_persistent_order_newest_first():
    # E1: the backend log is a persistent SQLite table; entries() reads it newest first
    logstore.reset()
    handler = logstore.BackendLogHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("test.logstore.persist")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        for i in range(5):
            logger.info("msg-%d", i)
        entries = handler.entries(limit=10)
        assert [e["message"] for e in entries][:5] == ["msg-4", "msg-3", "msg-2", "msg-1", "msg-0"]  # newest first
        assert all(e["level"] == "INFO" and e["logger"] == "test.logstore.persist" and e["ts"] for e in entries)
    finally:
        logger.removeHandler(handler)
    logstore.reset()


def test_backend_log_retention_24h():
    # E1: entries older than 24 h are purged on write, younger ones stay
    logstore.reset()
    from sqlalchemy import text

    old_ts = to_iso(datetime.now(timezone.utc) - timedelta(hours=25))
    new_ts = to_iso(datetime.now(timezone.utc) - timedelta(hours=1))
    db = logstore._session()
    try:
        db.execute(
            text("INSERT INTO backend_log_entries (ts, ts_epoch, level, logger, message) VALUES (:ts,:e,'INFO','t','old-entry')"),
            {"ts": old_ts, "e": logstore._ts_epoch(old_ts)},
        )
        db.execute(
            text("INSERT INTO backend_log_entries (ts, ts_epoch, level, logger, message) VALUES (:ts,:e,'INFO','t','new-entry')"),
            {"ts": new_ts, "e": logstore._ts_epoch(new_ts)},
        )
        db.execute(
            text("INSERT INTO daemon_log_entries (device_id, boot_id, seq, ts, ts_epoch, level, logger, message) VALUES (1,'b',1,:ts,:e,'INFO','d','old-daemon')"),
            {"ts": old_ts, "e": logstore._ts_epoch(old_ts)},
        )
        db.execute(
            text("INSERT INTO daemon_log_entries (device_id, boot_id, seq, ts, ts_epoch, level, logger, message) VALUES (1,'b',2,:ts,:e,'INFO','d','new-daemon')"),
            {"ts": new_ts, "e": logstore._ts_epoch(new_ts)},
        )
        db.commit()
    finally:
        db.close()
    # trigger a write -> purge runs
    logging.getLogger("test.logstore.retention").warning("trigger write")
    logstore.record_daemon_logs(1, [{"seq": 3, "boot_id": "b", "ts": to_iso(datetime.now(timezone.utc)), "level": "INFO", "logger": "d", "message": "fresh"}])
    backend_msgs = [e["message"] for e in logstore.backend_logs(limit=100)]
    assert "old-entry" not in backend_msgs and "new-entry" in backend_msgs
    daemon_msgs = [e["message"] for e in logstore.daemon_logs(limit=100)]
    assert "old-daemon" not in daemon_msgs and "new-daemon" in daemon_msgs and "fresh" in daemon_msgs
    logstore.reset()


def test_log_store_survives_restart_on_same_db():
    # E1: a fresh store instance on the same DB file (simulated restart: engine
    # globals dropped) loses no entries
    logstore.reset()
    logstore.record_daemon_logs(1, [
        {"seq": 1, "boot_id": "b1", "ts": to_iso(datetime.now(timezone.utc) - timedelta(seconds=2)), "level": "INFO", "logger": "daemon", "message": "persist-a"},
        {"seq": 2, "boot_id": "b1", "ts": to_iso(datetime.now(timezone.utc) - timedelta(seconds=1)), "level": "ERROR", "logger": "daemon", "message": "persist-b"},
    ])
    logging.getLogger("test.logstore.restart").warning("persist-backend")
    import app.db as db_mod

    db_mod._engine = None
    db_mod._SessionLocal = None  # simulated restart: new engine on the same DATABASE_URL file
    logstore._log_engine = None
    logstore._log_session_factory = None  # same for the log-store engine (own logs DB file)
    try:
        stored = logstore.daemon_logs(limit=100)
        assert [e["seq"] for e in stored] == [2, 1]  # dedup keys persisted, order kept
        assert any(e["message"] == "persist-backend" for e in logstore.backend_logs(limit=100))
        # dedup still works after the "restart" (UNIQUE constraint in the DB)
        assert logstore.record_daemon_logs(1, [
            {"seq": 1, "boot_id": "b1", "ts": to_iso(datetime.now(timezone.utc) - timedelta(seconds=2)), "level": "INFO", "logger": "daemon", "message": "persist-a"},
            {"seq": 3, "boot_id": "b1", "ts": to_iso(datetime.now(timezone.utc)), "level": "INFO", "logger": "daemon", "message": "persist-c"},
        ]) == 3
        assert len(logstore.daemon_logs(limit=100)) == 3
    finally:
        logstore.reset()


def test_audit_log_keeps_full_event_inventory(client, seeded, api_db):
    # E1: audit entries are never purged - the audit endpoint returns the complete
    # inventory of the event
    from app.services import audit as audit_svc

    for i in range(5):
        audit_svc.log_action(api_db, "config_change", {"event_id": 1, "key": f"k{i}", "old_value": None, "new_value": i}, actor_user_id=seeded["admin"].id)
    api_db.commit()
    _login(client, "admin", "admin-password-123")
    r = client.get("/api/admin/audit")
    assert r.status_code == 200
    entries = r.json()["entries"]
    assert len(entries) >= 5
    assert {e["payload"].get("key") for e in entries if e["action"] == "config_change"} >= {f"k{i}" for i in range(5)}


def test_record_daemon_logs_dedup_by_boot_id_and_seq():
    logstore.reset()
    entries = [
        {"seq": 1, "boot_id": "b1", "ts": "t1", "level": "INFO", "logger": "daemon", "message": "a"},
        {"seq": 2, "boot_id": "b1", "ts": "t2", "level": "ERROR", "logger": "daemon", "message": "b"},
        {"seq": 3, "boot_id": "b1", "ts": "t3", "level": "WARNING", "logger": "daemon", "message": "c"},
    ]
    assert logstore.record_daemon_logs(1, entries) == 3
    assert logstore.record_daemon_logs(1, entries) == 3  # resend after 409: dedup, no duplicates
    assert logstore.record_daemon_logs(1, [{"seq": 1, "boot_id": "b2", "ts": "t4", "level": "INFO", "logger": "daemon", "message": "reboot"}]) == 1
    stored = logstore.daemon_logs(limit=100)
    assert len(stored) == 4  # 3 from b1 + 1 from b2 (seq restarts per boot, key includes boot_id)
    assert stored[0]["message"] == "reboot"  # newest first
    logstore.reset()


# --- heartbeat log transport ---


def _heartbeat_payload(with_log=True, heavy=True):
    payload = {
        "spotify_process_status": "running",
        "playback": {"playing": True, "title": "T", "artist": "A", "position_ms": 1},
    }
    if heavy:
        payload["audio_devices"] = [{"id": "d1", "name": "Speaker", "is_default": True}]
    if with_log:
        payload["log"] = [
            {"seq": 1, "boot_id": "b1", "ts": to_iso(datetime.now(timezone.utc) - timedelta(seconds=2)), "level": "INFO", "logger": "daemon", "message": "beat ok"},
            {"seq": 2, "boot_id": "b1", "ts": to_iso(datetime.now(timezone.utc) - timedelta(seconds=1)), "level": "ERROR", "logger": "daemon.control.linux", "message": "pactl failed"},
        ]
    return payload


def test_heartbeat_stores_log_and_returns_log_ack(client, seeded):
    logstore.reset()
    r = client.post("/api/device/heartbeat", json=_heartbeat_payload(), headers={"X-Device-Token": "tok"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["log_ack"] == 2  # highest stored seq (MOD-130)
    entries = logstore.daemon_logs(limit=10)
    assert [e["seq"] for e in entries] == [2, 1]  # newest first
    assert entries[0]["level"] == "ERROR" and entries[0]["device_id"] == 1
    logstore.reset()


def test_heartbeat_log_not_in_last_report_json(client, seeded, api_db):
    from sqlalchemy import select

    logstore.reset()
    client.post("/api/device/heartbeat", json=_heartbeat_payload(), headers={"X-Device-Token": "tok"})
    device = api_db.execute(select(PlaybackDevice)).scalars().first()
    assert "log" not in json.loads(device.last_report_json)  # MOD-130: stored separately


def test_heartbeat_409_resend_deduplicates(client, seeded):
    logstore.reset()
    light = _heartbeat_payload(heavy=False)
    r = client.post("/api/device/heartbeat", json=light, headers={"X-Device-Token": "tok"})
    assert r.status_code == 409  # heavy payload requested; no log_ack yet
    r2 = client.post("/api/device/heartbeat", json=_heartbeat_payload(), headers={"X-Device-Token": "tok"})
    assert r2.json()["log_ack"] == 2
    assert len(logstore.daemon_logs(limit=100)) == 2  # dedup across the 409 resend (MOD-130)


# --- admin endpoints ---


def test_admin_logs_endpoints_forbidden_without_permission(client, seeded):
    _login(client, "bob", "bob-password-123")  # plain user has no logs.*.view
    assert client.get("/api/admin/logs/backend").status_code == 403
    assert client.get("/api/admin/logs/daemon").status_code == 403


def test_admin_logs_endpoints_return_entries_for_admin(client, seeded):
    logstore.reset()
    logging.getLogger("lan-playlist.test").warning("Backend-Testwarnung")
    client.post("/api/device/heartbeat", json=_heartbeat_payload(), headers={"X-Device-Token": "tok"})
    _login(client, "admin", "admin-password-123")
    r = client.get("/api/admin/logs/backend?limit=50")
    assert r.status_code == 200
    backend_entries = r.json()["entries"]
    assert any(e["message"] == "Backend-Testwarnung" and e["level"] == "WARNING" for e in backend_entries)
    r = client.get("/api/admin/logs/daemon?limit=50")
    assert r.status_code == 200
    daemon_entries = r.json()["entries"]
    assert [e["seq"] for e in daemon_entries] == [2, 1]
    assert all(e["device_id"] == 1 for e in daemon_entries)
    # limit is respected
    r = client.get("/api/admin/logs/daemon?limit=1")
    assert len(r.json()["entries"]) == 1
    logstore.reset()


# --- MOD-374: server-side filters on both admin log endpoints ---


def _seed_backend_entries():
    logstore.reset()
    import logging as _logging

    lg_alpha = _logging.getLogger("lan-playlist.test.alpha")
    lg_beta = _logging.getLogger("lan-playlist.test.beta")
    for lg in (lg_alpha, lg_beta):
        lg.setLevel(_logging.INFO)
    lg_alpha.error("alpha Fehler eins")
    lg_beta.warning("beta Warnung zwei")
    lg_alpha.info("alpha Info drei")


def _seed_daemon_entries():
    logstore.reset()
    logstore.record_daemon_logs(1, [
        {"seq": 1, "boot_id": "b1", "ts": to_iso(datetime.now(timezone.utc) - timedelta(seconds=2)), "level": "INFO", "logger": "daemon", "message": "beat ok"},
        {"seq": 2, "boot_id": "b1", "ts": to_iso(datetime.now(timezone.utc) - timedelta(seconds=1)), "level": "ERROR", "logger": "daemon.control.linux", "message": "pactl failed hard"},
    ])
    logstore.record_daemon_logs(2, [
        {"seq": 1, "boot_id": "b2", "ts": to_iso(datetime.now(timezone.utc)), "level": "WARNING", "logger": "daemon.supervisor", "message": "client not recognized"},
    ])


def test_backend_logs_filter_level(client, seeded):
    _seed_backend_entries()
    _login(client, "admin", "admin-password-123")
    r = client.get("/api/admin/logs/backend?level=ERROR")
    assert r.status_code == 200
    entries = r.json()["entries"]
    assert [e["level"] for e in entries] == ["ERROR"]
    logstore.reset()


def test_backend_logs_filter_logger_substring_case_insensitive(client, seeded):
    _seed_backend_entries()
    _login(client, "admin", "admin-password-123")
    entries = client.get("/api/admin/logs/backend?logger=ALPHA").json()["entries"]
    assert len(entries) == 2 and all("alpha" in e["logger"] for e in entries)
    logstore.reset()


def test_backend_logs_filter_q_message_substring(client, seeded):
    _seed_backend_entries()
    _login(client, "admin", "admin-password-123")
    entries = client.get("/api/admin/logs/backend?q=WARNUNG").json()["entries"]
    assert len(entries) == 1 and entries[0]["message"] == "beta Warnung zwei"
    logstore.reset()


def test_backend_logs_filter_combined_and_invalid_ignored(client, seeded):
    _seed_backend_entries()
    _login(client, "admin", "admin-password-123")
    entries = client.get("/api/admin/logs/backend?level=warning&logger=beta&q=warnung").json()["entries"]
    assert len(entries) == 1 and entries[0]["level"] == "WARNING"
    # invalid level value is ignored, not 422
    r = client.get("/api/admin/logs/backend?level=BOGUS")
    assert r.status_code == 200 and len(r.json()["entries"]) == 3
    # limit still works together with filters
    entries = client.get("/api/admin/logs/backend?logger=alpha&limit=1").json()["entries"]
    assert len(entries) == 1
    logstore.reset()


def test_daemon_logs_filter_level(client, seeded):
    _seed_daemon_entries()
    _login(client, "admin", "admin-password-123")
    entries = client.get("/api/admin/logs/daemon?level=ERROR").json()["entries"]
    assert len(entries) == 1 and entries[0]["message"] == "pactl failed hard"
    logstore.reset()


def test_daemon_logs_filter_logger(client, seeded):
    _seed_daemon_entries()
    _login(client, "admin", "admin-password-123")
    entries = client.get("/api/admin/logs/daemon?logger=Supervisor").json()["entries"]
    assert len(entries) == 1 and entries[0]["device_id"] == 2
    logstore.reset()


def test_daemon_logs_filter_q(client, seeded):
    _seed_daemon_entries()
    _login(client, "admin", "admin-password-123")
    entries = client.get("/api/admin/logs/daemon?q=PACTL").json()["entries"]
    assert len(entries) == 1 and entries[0]["level"] == "ERROR"
    logstore.reset()


def test_daemon_logs_filter_device_id(client, seeded):
    _seed_daemon_entries()
    _login(client, "admin", "admin-password-123")
    entries = client.get("/api/admin/logs/daemon?device_id=2").json()["entries"]
    assert len(entries) == 1 and entries[0]["device_id"] == 2
    # invalid device_id is ignored, not 422
    r = client.get("/api/admin/logs/daemon?device_id=abc")
    assert r.status_code == 200 and len(r.json()["entries"]) == 3
    logstore.reset()


def test_daemon_logs_filter_combined(client, seeded):
    _seed_daemon_entries()
    _login(client, "admin", "admin-password-123")
    entries = client.get("/api/admin/logs/daemon?level=WARNING&logger=supervisor&device_id=2").json()["entries"]
    assert len(entries) == 1 and entries[0]["message"] == "client not recognized"
    entries = client.get("/api/admin/logs/daemon?level=WARNING&device_id=1").json()["entries"]
    assert entries == []  # the only WARNING belongs to device 2
    logstore.reset()


# --- D-106: dedicated log-view permissions (logs.backend.view / logs.daemon.view) ---


def _make_role_user(api_db, name, perms):
    import json as _json

    from app.models import Role, User

    api_db.add(Role(name=name, display_name=name, permissions=_json.dumps(perms), is_default=0, is_admin_role=0))
    api_db.add(User(username=name, role=name, password_hash=hash_password(f"{name}-password-123"), login_disabled=0, created_at=to_iso(datetime.now(timezone.utc))))
    api_db.commit()


def test_logs_endpoints_403_for_logs_audit_view_only_role(client, seeded, api_db):
    # B5: logs.audit.view opens only the audit endpoints, never the log endpoints
    _make_role_user(api_db, "auditor", {"logs.audit.view": True})
    assert _login(client, "auditor", "auditor-password-123").status_code == 200
    assert client.get("/api/admin/logs/backend").status_code == 403
    assert client.get("/api/admin/logs/daemon").status_code == 403
    # audit endpoint itself stays open for logs.audit.view
    assert client.get("/api/admin/audit").status_code == 200


def test_logs_endpoints_200_with_the_new_keys(client, seeded, api_db):
    _make_role_user(api_db, "logviewer", {"logs.backend.view": True, "logs.daemon.view": True})
    assert _login(client, "logviewer", "logviewer-password-123").status_code == 200
    assert client.get("/api/admin/logs/backend").status_code == 200
    assert client.get("/api/admin/logs/daemon").status_code == 200
    # but not the audit log
    assert client.get("/api/admin/audit").status_code == 403


def test_b5_audit_endpoints_require_logs_audit_view(client, seeded, api_db):
    # B5: logs.audit.view guards BOTH audit endpoints (GET list + POST revert);
    # the old audit.view key no longer opens anything
    from app.services import audit as audit_svc

    entry = audit_svc.log_action(api_db, "budget_correction", {"event_id": 1, "user_id": seeded["user"].id, "delta_sec": 60, "day_index": 1}, actor_user_id=seeded["admin"].id)
    api_db.commit()
    _make_role_user(api_db, "oldkey", {"audit.view": True})
    assert _login(client, "oldkey", "oldkey-password-123").status_code == 200
    assert client.get("/api/admin/audit").status_code == 403
    assert client.post(f"/api/admin/audit/{entry.id}/revert").status_code == 403
    client.cookies.clear()
    _make_role_user(api_db, "logauditor", {"logs.audit.view": True})
    assert _login(client, "logauditor", "logauditor-password-123").status_code == 200
    assert client.get("/api/admin/audit").status_code == 200
    assert client.post(f"/api/admin/audit/{entry.id}/revert").status_code == 200


def test_b5_migrate_renames_audit_view_in_stored_role_json():
    # B5: idempotent one-time migration in db._migrate - audit.view=true becomes
    # logs.audit.view=true unless logs.audit.view is already set in the role JSON
    import json as _json

    from sqlalchemy import create_engine, text

    from app.db import Base, _migrate
    from app.models import Role  # noqa: F401  (register tables)

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO roles (name, display_name, permissions, is_default, is_admin_role) VALUES ('r1','R1',:p,0,0)"), {"p": _json.dumps({"audit.view": True})})
        conn.execute(text("INSERT INTO roles (name, display_name, permissions, is_default, is_admin_role) VALUES ('r2','R2',:p,0,0)"), {"p": _json.dumps({"audit.view": True, "logs.audit.view": False})})
    _migrate(engine)
    with engine.connect() as conn:
        perms = {r[0]: _json.loads(r[1]) for r in conn.execute(text("SELECT name, permissions FROM roles")).all()}
    assert perms["r1"].get("logs.audit.view") is True, perms["r1"]
    # already-set key wins: no overwrite (idempotent, never downgrades)
    assert perms["r2"].get("logs.audit.view") is False, perms["r2"]
    _migrate(engine)  # second run must be a no-op
    with engine.connect() as conn:
        perms2 = {r[0]: _json.loads(r[1]) for r in conn.execute(text("SELECT name, permissions FROM roles")).all()}
    assert perms2 == perms


def test_e3_migrate_renames_three_permission_keys_idempotent():
    # E3: idempotent one-time migration in db._migrate - lockdown/budget.correct/
    # gaming.confirm =true become users.lockdown/users.budget.correct/users.gaming.confirm=true
    # unless the new key is already set in the role JSON; a second run changes nothing
    import json as _json

    from sqlalchemy import create_engine, text

    from app.db import Base, _migrate
    from app.models import Role  # noqa: F401  (register tables)

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO roles (name, display_name, permissions, is_default, is_admin_role) VALUES ('r1','R1',:p,0,0)"), {"p": _json.dumps({"lockdown": True, "budget.correct": True, "gaming.confirm": True})})
        conn.execute(text("INSERT INTO roles (name, display_name, permissions, is_default, is_admin_role) VALUES ('r2','R2',:p,0,0)"), {"p": _json.dumps({"lockdown": True, "users.lockdown": False})})
    _migrate(engine)
    with engine.connect() as conn:
        perms = {r[0]: _json.loads(r[1]) for r in conn.execute(text("SELECT name, permissions FROM roles")).all()}
    assert perms["r1"].get("users.lockdown") is True
    assert perms["r1"].get("users.budget.correct") is True
    assert perms["r1"].get("users.gaming.confirm") is True
    # already-set new key wins: no overwrite (idempotent, never downgrades)
    assert perms["r2"].get("users.lockdown") is False, perms["r2"]
    _migrate(engine)  # second run must be a no-op
    with engine.connect() as conn:
        perms2 = {r[0]: _json.loads(r[1]) for r in conn.execute(text("SELECT name, permissions FROM roles")).all()}
    assert perms2 == perms


def test_logs_endpoints_partial_keys(client, seeded, api_db):
    _make_role_user(api_db, "backendonly", {"logs.backend.view": True})
    assert _login(client, "backendonly", "backendonly-password-123").status_code == 200
    assert client.get("/api/admin/logs/backend").status_code == 200
    assert client.get("/api/admin/logs/daemon").status_code == 403


def test_permission_matrix_has_24_keys_and_admin_role_unchanged():
    from app.models import ALL_PERMISSIONS, PERMISSIONS

    assert len(PERMISSIONS) == 26  # ... + plugins.manage (PLG-ANF-009)
    assert "logs.backend.view" in PERMISSIONS and "logs.daemon.view" in PERMISSIONS
    assert "playlist.sync" in PERMISSIONS and ALL_PERMISSIONS["playlist.sync"] is True
    assert "stats.export" in PERMISSIONS and ALL_PERMISSIONS["stats.export"] is True
    assert "controls.volume" in PERMISSIONS and ALL_PERMISSIONS["controls.volume"] is True
    assert ALL_PERMISSIONS["logs.backend.view"] is True and ALL_PERMISSIONS["logs.daemon.view"] is True
    assert "plugins.manage" in PERMISSIONS and ALL_PERMISSIONS["plugins.manage"] is True


# --- D-451: clear log stores per tab (DELETE endpoints) ---


def test_clear_log_endpoints_forbidden_without_permission(client, seeded):
    _login(client, "bob", "bob-password-123")  # plain user has no logs.*.view
    assert client.delete("/api/admin/logs/backend").status_code == 403
    assert client.delete("/api/admin/logs/daemon").status_code == 403
    assert client.delete("/api/admin/audit").status_code == 403


def test_clear_log_endpoints_delete_all_and_audit_themselves(client, seeded, api_db):
    from app.services import audit as audit_svc

    logstore.reset()
    logging.getLogger("lan-playlist.test").warning("Backend-Testwarnung")
    client.post("/api/device/heartbeat", json=_heartbeat_payload(), headers={"X-Device-Token": "tok"})
    audit_svc.log_action(api_db, "config_change", {"key": "k", "old_value": None, "new_value": 1}, actor_user_id=seeded["admin"].id)
    api_db.commit()
    _login(client, "admin", "admin-password-123")

    r = client.delete("/api/admin/logs/backend")
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["deleted"] >= 1
    remaining = client.get("/api/admin/logs/backend").json()["entries"]
    assert all("Backend-Testwarnung" not in e["message"] for e in remaining), "D-451: backend log must be cleared"

    r = client.delete("/api/admin/logs/daemon")
    assert r.status_code == 200 and r.json()["deleted"] >= 1
    assert client.get("/api/admin/logs/daemon").json()["entries"] == [], "D-451: daemon log must be cleared"

    r = client.delete("/api/admin/audit")
    assert r.status_code == 200 and r.json()["deleted"] >= 1
    entries = client.get("/api/admin/audit").json()["entries"]
    # only the logs_clear audit entries themselves remain (aendert D-431: explicitly clearable now)
    assert entries and all(e["action"] == "logs_clear" and e["payload"]["target"] == "audit" for e in entries), f"D-451: {entries}"
