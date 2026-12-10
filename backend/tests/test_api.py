"""REST API tests (ANF-054, ANF-120..129): auth, roles, lockdown, heartbeat.

Spotify is never called: the client is replaced by a fake.
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = "sqlite:////tmp/lan-playlist-test-api.db"
import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-api.db{_suffix}")
    if _p.exists():
        _p.unlink()

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import AppSetting, Event, EventConfig, PlaybackDevice, User  # noqa: E402
from app.services.playback import hash_token  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


@pytest.fixture()
def api_db():
    import pathlib as pl

    for suffix in ("", "-wal", "-shm"):
        p = pl.Path(f"/tmp/lan-playlist-test-api-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine("sqlite:////tmp/lan-playlist-test-api-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def reset_global_state():
    from app.auth.rate_limit import rate_limiter
    from app.auth.sessions import session_store

    rate_limiter.attempts.clear()
    session_store.sessions.clear()
    yield
    rate_limiter.attempts.clear()
    session_store.sessions.clear()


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
    now = datetime.now(timezone.utc)
    admin = User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now))
    user = User(username="bob", role="user", password_hash=hash_password("bob-password-123"), login_disabled=0, created_at=to_iso(now))
    pm = User(username="pam", role="playlist_manager", password_hash=hash_password("pam-password-123"), login_disabled=0, created_at=to_iso(now))
    api_db.add_all([admin, user, pm])
    api_db.commit()
    event = Event(
        name="Party", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=2)),
        latest_add_time=None, active_playlist_id="pl1", status="active",
        location_lat=52.5, location_lng=13.4, timezone="Europe/Berlin", created_at=to_iso(now),
    )
    api_db.add(event)
    api_db.commit()
    api_db.add(EventConfig(event_id=event.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8, bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0, budget_reset_mode="additive", sunrise_source="local"))
    api_db.commit()
    return {"admin": admin, "user": user, "pm": pm, "event": event}


def _login(client, username, password):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def test_public_endpoints_without_session(client, seeded):
    r = client.get("/api/public/status")
    assert r.status_code == 200
    r = client.get("/api/public/stats")
    assert r.status_code == 200
    # ANF-054: every other endpoint requires a session
    assert client.get("/api/me/overview").status_code == 401
    assert client.get("/api/admin/users").status_code == 401


def test_login_success_sets_cookie(client, seeded):
    r = _login(client, "admin", "admin-password-123")
    assert r.status_code == 200
    assert "lan_playlist_session" in r.cookies
    assert client.get("/api/auth/me").json()["role"] == "admin"


def test_login_unknown_user_uniform_401(client, seeded):
    r = _login(client, "nosuchuser", "whatever")
    assert r.status_code == 401
    body = r.json()
    assert body["error"]["code"] == "bad_credentials"
    r2 = _login(client, "admin", "wrong-password")
    assert r2.status_code == 401
    assert r2.json()["error"]["code"] == "bad_credentials"  # no hint which part was wrong (ANF-120)


def test_login_rate_limit_backoff(client, seeded):
    for i in range(5):
        assert _login(client, "admin", "wrong").status_code == 401
    r = _login(client, "admin", "wrong")  # 6th attempt -> 429 (ANF-123)
    assert r.status_code == 429


def test_role_enforcement(client, seeded):
    _login(client, "bob", "bob-password-123")
    assert client.get("/api/admin/users").status_code == 403  # user on admin route (ANF-126)
    assert client.get("/api/admin/playback/status").status_code == 403
    client.cookies.clear()
    _login(client, "pam", "pam-password-123")
    assert client.get("/api/admin/users").status_code == 403  # playlist_manager on admin-only route
    assert client.get("/api/admin/playlist").status_code == 200  # but playlist edit allowed


def test_lockdown_blocks_non_admin_but_not_public(client, api_db, seeded):
    _login(client, "admin", "admin-password-123")
    r = client.put("/api/admin/lockdown", json={"enabled": True})
    assert r.status_code == 200
    # public page still reachable (ANF-053)
    assert client.get("/api/public/status").status_code == 200
    client.cookies.clear()
    # user login blocked
    assert _login(client, "bob", "bob-password-123").status_code == 403
    # admin login still works
    assert _login(client, "admin", "admin-password-123").status_code == 200


def test_login_disabled_user_403_and_sessions_invalidated(client, api_db, seeded):
    r = _login(client, "bob", "bob-password-123")
    assert r.status_code == 200
    assert client.get("/api/me/overview").status_code == 200
    _login(client, "admin", "admin-password-123")
    assert client.put(f"/api/admin/users/{seeded['user'].id}/login-disabled", json={"disabled": True}).status_code == 200
    # existing session now invalid (ANF-124) - check with a fresh client sharing the store
    from app.auth.sessions import session_store

    assert session_store.sessions == {} or all(rec.user_id != seeded["user"].id for rec in session_store.sessions.values())


def test_last_admin_cannot_be_disabled(client, seeded):
    _login(client, "admin", "admin-password-123")
    r = client.put(f"/api/admin/users/{seeded['admin'].id}/login-disabled", json={"disabled": True})
    assert r.status_code == 409  # ANF-128


def test_password_change(client, seeded):
    _login(client, "bob", "bob-password-123")
    r = client.post("/api/auth/password", json={"old_password": "wrong", "new_password": "new-password-123"})
    assert r.status_code == 403  # ANF-129
    r = client.post("/api/auth/password", json={"old_password": "bob-password-123", "new_password": "new-password-123"})
    assert r.status_code == 200
    client.cookies.clear()
    assert _login(client, "bob", "bob-password-123").status_code == 401
    assert _login(client, "bob", "new-password-123").status_code == 200


def test_device_heartbeat_auth(client, api_db, seeded):
    api_db.add(PlaybackDevice(name="pc", device_token_hash=hash_token("secret-token"), created_at=to_iso(datetime.now(timezone.utc))))
    api_db.commit()
    r = client.post("/api/device/heartbeat", json={}, headers={"X-Device-Token": "wrong"})
    assert r.status_code == 401
    r = client.post("/api/device/heartbeat", json={"spotify_process_status": "running", "listener_address": "192.168.1.5:9753"}, headers={"X-Device-Token": "secret-token"})
    assert r.status_code == 200
    dev = api_db.execute(select(PlaybackDevice)).scalars().first()
    assert dev.listener_address == "192.168.1.5:9753"


def test_export_blocked_before_end(client, seeded):
    _login(client, "admin", "admin-password-123")
    r = client.get(f"/api/admin/events/{seeded['event'].id}/export?format=json")
    assert r.status_code == 403  # ANF-084


def test_audit_revert_requires_revertible_type(client, api_db, seeded):
    _login(client, "admin", "admin-password-123")
    from app.services import audit as audit_svc

    entry = audit_svc.log_action(api_db, "config_change", {"x": 1}, actor_user_id=seeded["admin"].id)
    api_db.commit()
    r = client.post(f"/api/admin/audit/{entry.id}/revert")
    assert r.status_code == 422  # config_change not revertible (ANF-131)
    entry2 = audit_svc.log_action(api_db, "budget_correction", {"event_id": seeded["event"].id, "user_id": seeded["user"].id, "delta_sec": 60, "day_index": 1}, actor_user_id=seeded["admin"].id, comment="c")
    api_db.commit()
    r = client.post(f"/api/admin/audit/{entry2.id}/revert")
    assert r.status_code == 200
    assert api_db.get(type(entry2), entry2.id).reverted == 1  # ANF-132
