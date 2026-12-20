"""Volume mode tests (everyone / admin / schedule): migration, permission key
controls.volume, public + admin volume endpoints, volume channel, volume schedule
curve, scheduler registration. Spotify/daemon calls are mocked."""

import json
import os
import pathlib as _pl
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-volume-modes.db"

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-volume-modes.db{_suffix}")
    if _p.exists():
        _p.unlink()

from app.db import Base, _migrate, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import ALL_PERMISSIONS, PERMISSIONS, AppSetting, Event, EventConfig, EventVolumeSchedule, PlaybackDevice, Role, User  # noqa: E402
from app.services import volume as volume_svc  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


@pytest.fixture()
def vdb():
    for suffix in ("", "-wal", "-shm"):
        p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-volume-modes-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-volume-modes-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    from tests.conftest import seed_roles
    from app.auth.passwords import hash_password

    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(Event(
        name="LAN", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=1)),
        status="active", active_playlist_id="pl1", timezone="Europe/Berlin", created_at=to_iso(now),
        location_lat=52.5, location_lng=13.4,
    ))
    session.commit()
    session.add(EventConfig(
        event_id=1, budget_day1_min=10, budget_following_days_min=5, max_song_min=8,
        bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0,
        budget_reset_mode="additive", sunrise_source="sunrise",
    ))
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def client(vdb):
    app = create_app()

    def override_get_db():
        yield vdb

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _login(client, username, password):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def _login_admin(client):
    assert _login(client, "admin", "admin-password-123").status_code == 200


def _set_mode(vdb, mode):
    cfg = vdb.get(EventConfig, 1)
    cfg.volume_mode = mode
    vdb.commit()


def _add_role_user(vdb, name, perms):
    from app.auth.passwords import hash_password

    vdb.add(Role(name=name, display_name=name, permissions=json.dumps(perms), is_default=0, is_admin_role=0))
    vdb.add(User(username=name, role=name, password_hash=hash_password("password-123"), login_disabled=0, created_at=to_iso(datetime.now(timezone.utc))))
    vdb.commit()


@pytest.fixture()
def mock_webapi(monkeypatch):
    """Capture webapi_action calls of the volume service without any Spotify call."""
    calls = []

    async def fake_webapi_action(db, action, client, actor_id, args=None):
        calls.append({"action": action, "actor_id": actor_id, "args": args})
        return {"ok": True, "state": {"action": action}}

    monkeypatch.setattr(volume_svc, "webapi_action", fake_webapi_action)
    return calls


# --- migration ---


def test_migration_fresh_db_has_volume_mode_and_schedule_table(db):
    cols = [r[1] for r in db.execute(text("PRAGMA table_info(event_config)"))]
    assert "volume_mode" in cols
    assert db.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='event_volume_schedule'")).scalar() == "event_volume_schedule"
    # default admin on insert without explicit value
    from tests.conftest import seed_roles  # noqa: F401

    e = Event(name="E2", start_ts=to_iso(datetime.now(timezone.utc)), end_ts=to_iso(datetime.now(timezone.utc) + timedelta(days=1)), active_playlist_id="p", status="active", location_lat=1.0, location_lng=2.0, timezone="UTC", created_at=to_iso(datetime.now(timezone.utc)))
    db.add(e)
    db.commit()
    cfg = EventConfig(event_id=e.id, budget_day1_min=1, budget_following_days_min=1, max_song_min=1, bonus_min_min=1, bonus_max_min=2, bonus_per_day=1, add_after_sunrise=0, gaming_required=0, budget_reset_mode="additive", sunrise_source="sunrise")
    db.add(cfg)
    db.commit()
    assert cfg.volume_mode == "admin"
    # idempotent: second migrate run changes nothing
    _migrate(db.get_bind())


def test_migration_existing_role_with_monitoring_control_inherits_controls_volume(db):
    db.add(Role(name="legacy", display_name="Legacy", permissions=json.dumps({"monitoring.control": True}), is_default=0, is_admin_role=0))
    db.add(Role(name="plain", display_name="Plain", permissions=json.dumps({"monitoring.view": True}), is_default=0, is_admin_role=0))
    db.commit()
    _migrate(db.get_bind())
    legacy = json.loads(db.get(Role, "legacy").permissions)
    plain = json.loads(db.get(Role, "plain").permissions)
    assert legacy.get("controls.volume") is True
    assert "controls.volume" not in plain
    first = json.dumps(legacy, sort_keys=True)
    _migrate(db.get_bind())  # second run changes nothing (idempotent)
    assert json.dumps(json.loads(db.get(Role, "legacy").permissions), sort_keys=True) == first


def test_permissions_contain_controls_volume():
    assert "controls.volume" in PERMISSIONS
    assert ALL_PERMISSIONS["controls.volume"] is True


# --- config endpoint ---


def test_put_config_volume_mode_valid_and_invalid(client, vdb):
    _login_admin(client)
    for mode in ("everyone", "admin", "schedule"):
        r = client.put("/api/admin/events/1/config", json={"volume_mode": mode})
        assert r.status_code == 200, r.text
        assert vdb.get(EventConfig, 1).volume_mode == mode
    r = client.put("/api/admin/events/1/config", json={"volume_mode": "loud"})
    assert r.status_code == 422
    body = r.json()
    assert "Lautstärke-Modus" in body["error"]["message"]
    # serialized config carries volume_mode
    r = client.get("/api/admin/events")
    assert r.status_code == 200
    cfg = next(e for e in r.json()["events"] if e["id"] == 1)["config"]
    assert cfg["volume_mode"] == "schedule"


# --- public volume endpoint ---


def test_public_volume_everyone_without_login(client, vdb, mock_webapi):
    _set_mode(vdb, "everyone")
    r = client.post("/api/public/playback/volume", json={"percent": 42})
    assert r.status_code == 200, r.text
    assert mock_webapi == [{"action": "volume", "actor_id": None, "args": {"percent": 42, "device_id": None}}]


def test_public_volume_admin_without_login_403(client, vdb, mock_webapi):
    _set_mode(vdb, "admin")
    r = client.post("/api/public/playback/volume", json={"percent": 42})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "volume_mode_restricted"
    assert mock_webapi == []


def test_public_volume_admin_with_controls_volume_200(client, vdb, mock_webapi):
    _set_mode(vdb, "admin")
    _add_role_user(vdb, "voladmin", {"controls.volume": True})
    assert _login(client, "voladmin", "password-123").status_code == 200
    r = client.post("/api/public/playback/volume", json={"percent": 30})
    assert r.status_code == 200, r.text
    assert mock_webapi[0]["args"]["percent"] == 30
    assert mock_webapi[0]["actor_id"] is not None


def test_public_volume_monitoring_control_without_controls_volume_403(client, vdb, mock_webapi):
    _set_mode(vdb, "admin")
    _add_role_user(vdb, "mononly", {"monitoring.control": True})
    assert _login(client, "mononly", "password-123").status_code == 200
    r = client.post("/api/public/playback/volume", json={"percent": 30})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "volume_mode_restricted"
    assert mock_webapi == []


def test_public_volume_schedule_403(client, vdb, mock_webapi):
    _set_mode(vdb, "schedule")
    r = client.post("/api/public/playback/volume", json={"percent": 42})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "volume_mode_schedule"
    assert mock_webapi == []


def test_public_volume_no_event_409(client, vdb, mock_webapi):
    ev = vdb.get(Event, 1)
    ev.status = "finished"
    vdb.commit()
    r = client.post("/api/public/playback/volume", json={"percent": 42})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "no_event"


def test_public_volume_percent_out_of_range_422(client, vdb, mock_webapi):
    _set_mode(vdb, "everyone")
    r = client.post("/api/public/playback/volume", json={"percent": 101})
    assert r.status_code == 422
    assert mock_webapi == []


def test_public_volume_daemon_channel_uses_fresh_device(client, vdb, monkeypatch):
    _set_mode(vdb, "everyone")
    vdb.add(AppSetting(key="volume_channel", value="daemon_os"))
    dev = PlaybackDevice(name="PC", device_token_hash="h", last_seen=to_iso(datetime.now(timezone.utc)), created_at=to_iso(datetime.now(timezone.utc)))
    vdb.add(dev)
    vdb.commit()
    calls = []

    async def fake_daemon_action(db, device_id, action, actor_id, args=None, client=None):
        calls.append({"device_id": device_id, "action": action, "args": args})
        return {"ok": True}

    monkeypatch.setattr(volume_svc, "daemon_action", fake_daemon_action)
    r = client.post("/api/public/playback/volume", json={"percent": 55})
    assert r.status_code == 200, r.text
    assert calls == [{"device_id": dev.id, "action": "device_volume", "args": {"percent": 55}}]


# --- admin volume actions permission split ---


def test_admin_volume_actions_require_controls_volume(client, vdb, monkeypatch):
    import app.routes.admin_playback as ap

    calls = []

    async def fake_webapi(db, action, client_, actor_id, args=None):
        calls.append(("webapi", action))
        return {"ok": True}

    async def fake_daemon(db, device_id, action, actor_id, args=None, client=None):
        calls.append(("daemon", action))
        return {"ok": True}

    monkeypatch.setattr(ap, "webapi_action", fake_webapi)
    monkeypatch.setattr(ap, "daemon_action", fake_daemon)
    _add_role_user(vdb, "mononly", {"monitoring.control": True})
    assert _login(client, "mononly", "password-123").status_code == 200
    # volume actions need controls.volume -> 403
    assert client.post("/api/admin/playback/webapi/volume", json={"args": {"percent": 10}}).status_code == 403
    assert client.post("/api/admin/playback/daemon/1/volume", json={"args": {"percent": 10}}).status_code == 403
    assert client.post("/api/admin/playback/daemon/1/device_volume", json={"args": {"percent": 10}}).status_code == 403
    # non-volume actions stay on monitoring.control -> 200
    assert client.post("/api/admin/playback/webapi/pause", json={"args": {}}).status_code == 200
    assert client.post("/api/admin/playback/daemon/1/play").status_code == 200
    assert ("webapi", "volume") not in calls
    client.cookies.clear()
    # with controls.volume (and monitoring.control for the rest) all pass
    _add_role_user(vdb, "volctrl", {"monitoring.control": True, "controls.volume": True})
    assert _login(client, "volctrl", "password-123").status_code == 200
    assert client.post("/api/admin/playback/webapi/volume", json={"args": {"percent": 10}}).status_code == 200
    assert client.post("/api/admin/playback/daemon/1/volume", json={"args": {"percent": 10}}).status_code == 200
    assert client.post("/api/admin/playback/daemon/1/device_volume", json={"args": {"percent": 10}}).status_code == 200
    assert ("webapi", "volume") in calls


def test_admin_volume_actions_403_without_login(client, vdb):
    assert client.post("/api/admin/playback/webapi/volume", json={"args": {"percent": 10}}).status_code == 401


# --- volume channel ---


def test_volume_channel_get_put_and_audit(client, vdb):
    _login_admin(client)
    r = client.get("/api/admin/playback/volume-channel")
    assert r.status_code == 200 and r.json() == {"channel": "webapi"}
    r = client.put("/api/admin/playback/volume-channel", json={"channel": "daemon_os"})
    assert r.status_code == 200 and r.json() == {"ok": True, "channel": "daemon_os"}
    assert vdb.get(AppSetting, "volume_channel").value == "daemon_os"
    r = client.get("/api/admin/playback/volume-channel")
    assert r.json() == {"channel": "daemon_os"}
    # invalid channel -> 422
    r = client.put("/api/admin/playback/volume-channel", json={"channel": "bluetooth"})
    assert r.status_code == 422
    # audit config_change with key volume_channel
    from app.models import AuditLog

    entries = [json.loads(a.payload_json) for a in vdb.execute(select(AuditLog).where(AuditLog.action == "config_change")).scalars().all()]
    assert any(e.get("key") == "volume_channel" and e.get("new_value") == "daemon_os" for e in entries)


def test_volume_channel_route_requires_controls_volume(client, vdb):
    _add_role_user(vdb, "mononly", {"monitoring.control": True})
    assert _login(client, "mononly", "password-123").status_code == 200
    assert client.get("/api/admin/playback/volume-channel").status_code == 403
    assert client.put("/api/admin/playback/volume-channel", json={"channel": "webapi"}).status_code == 403


# --- volume schedule ---


def test_volume_schedule_put_get_and_audit(client, vdb):
    _login_admin(client)
    r = client.get("/api/admin/events/1/volume-schedule")
    assert r.status_code == 200 and r.json() == {"points": []}
    points = [{"minute": 720, "percent": 0}, {"minute": 0, "percent": 100}]
    r = client.put("/api/admin/events/1/volume-schedule", json={"points": points})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    # GET sorted by minute
    r = client.get("/api/admin/events/1/volume-schedule")
    assert r.json() == {"points": [{"minute": 0, "percent": 100}, {"minute": 720, "percent": 0}]}
    # atomic replace
    r = client.put("/api/admin/events/1/volume-schedule", json={"points": [{"minute": 60, "percent": 55}]})
    assert r.status_code == 200
    rows = vdb.execute(select(EventVolumeSchedule).where(EventVolumeSchedule.event_id == 1)).scalars().all()
    assert [(row.minute_of_day, row.percent) for row in rows] == [(60, 55)]
    from app.models import AuditLog

    entries = [json.loads(a.payload_json) for a in vdb.execute(select(AuditLog).where(AuditLog.action == "config_change")).scalars().all()]
    sched = [e for e in entries if e.get("key") == "volume_schedule"]
    assert sched and sched[-1]["event_id"] == 1 and sched[-1]["points"] == [{"minute": 60, "percent": 55}]


def test_volume_schedule_validation(client, vdb):
    _login_admin(client)
    assert client.put("/api/admin/events/1/volume-schedule", json={"points": [{"minute": 1440, "percent": 50}]}).status_code == 422
    assert client.put("/api/admin/events/1/volume-schedule", json={"points": [{"minute": 10, "percent": 101}]}).status_code == 422
    assert client.put("/api/admin/events/1/volume-schedule", json={"points": [{"minute": 10, "percent": 1}, {"minute": 10, "percent": 2}]}).status_code == 422


# --- schedule interpolation ---


def test_resolve_schedule_percent():
    r = volume_svc.resolve_schedule_percent
    assert r([], 100) is None
    assert r([(500, 42)], 100) == 42
    assert r([(0, 100), (720, 0)], 360) == 50
    assert r([(1380, 100), (60, 0)], 0) == 50  # wrap-around over midnight
    assert r([(1380, 100), (60, 0)], 1380) == 100
    assert r([(0, 100), (720, 0)], 1439) == 100
    assert r([(0, 80), (100, 20)], 50) == 50  # minute-exact edges


def test_compute_event_minute_respects_timezone():
    from types import SimpleNamespace

    ev = SimpleNamespace(timezone="Europe/Berlin")
    # 2024-01-15 23:30 UTC = 2024-01-16 00:30 Europe/Berlin -> minute 30
    assert volume_svc.compute_event_minute(ev, datetime(2024, 1, 15, 23, 30, tzinfo=timezone.utc)) == 30


async def test_apply_scheduled_volume_only_in_schedule_mode(db, event, mock_webapi):
    cfg = db.get(EventConfig, event.id)
    cfg.volume_mode = "everyone"
    db.add(EventVolumeSchedule(event_id=event.id, minute_of_day=0, percent=100))
    db.commit()
    assert await volume_svc.apply_scheduled_volume(db, now=datetime.now(timezone.utc)) is None
    assert mock_webapi == []


async def test_apply_scheduled_volume_sets_once_and_respects_timezone(db, event, mock_webapi):
    cfg = db.get(EventConfig, event.id)
    cfg.volume_mode = "schedule"
    db.add(EventVolumeSchedule(event_id=event.id, minute_of_day=0, percent=100))
    db.add(EventVolumeSchedule(event_id=event.id, minute_of_day=60, percent=0))
    db.commit()
    # event timezone Europe/Berlin: 2024-01-15 23:30 UTC = 00:30 local -> minute 30 -> 50 %
    now = datetime(2024, 1, 15, 23, 30, tzinfo=timezone.utc)
    result = await volume_svc.apply_scheduled_volume(db, now=now)
    assert result is not None and result.get("ok") is True
    assert mock_webapi[-1]["args"]["percent"] == 50
    assert mock_webapi[-1]["actor_id"] is None
    marker = db.get(AppSetting, f"volume_schedule_last_{event.id}")
    assert marker is not None and marker.value == "50"
    # same value again -> no new application (AppSetting marker)
    n = len(mock_webapi)
    assert await volume_svc.apply_scheduled_volume(db, now=now) is None
    assert len(mock_webapi) == n
    # next minute (31) -> 100 - 31/60*100 = 48.33 -> 48 % applied
    result = await volume_svc.apply_scheduled_volume(db, now=now + timedelta(minutes=1))
    assert result is not None
    assert mock_webapi[-1]["args"]["percent"] == 48


# --- public status carries volume fields ---


def test_public_status_carries_volume_mode_and_schedule_percent(client, vdb):
    _set_mode(vdb, "schedule")
    vdb.add(EventVolumeSchedule(event_id=1, minute_of_day=0, percent=100))
    vdb.add(EventVolumeSchedule(event_id=1, minute_of_day=60, percent=0))
    vdb.commit()
    body = client.get("/api/public/status").json()
    assert body["volume_mode"] == "schedule"
    assert isinstance(body["volume_schedule_percent"], int)
    _set_mode(vdb, "admin")
    vdb.commit()
    body = client.get("/api/public/status").json()
    assert body["volume_mode"] == "admin"
    assert body["volume_schedule_percent"] is None


# --- scheduler registration ---


def test_scheduler_registers_volume_schedule_job_with_one_second_interval(client):
    from app.main import scheduler

    job = scheduler.get_job("volume_schedule")
    assert job is not None
    assert job.trigger.interval == timedelta(seconds=1)
    assert job.misfire_grace_time == 1
    assert job.max_instances == 3
    assert job.coalesce is True
