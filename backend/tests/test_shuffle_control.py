"""D-103 (T3): shuffle/repeat/skip control on both channels + watchdog auto-disable.

Spotify is never called: httpx-level mock / fake clients (S-03).
"""

import asyncio
import json
import os

# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")
import sys
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models import AppSetting, AuditLog, PlaybackDevice, Song, SpotifyAccount  # noqa: E402
from app.scheduler import jobs  # noqa: E402
from app.services.playback import hash_token, webapi_action  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def _accounts(db):
    now = datetime.now(timezone.utc)
    future = to_iso(now + timedelta(hours=1))
    db.add(SpotifyAccount(account="playback", access_token="tok-pb", refresh_token="rt", expires_at=future, authorized_at=now, scopes="x"))
    db.add(SpotifyAccount(account="admin", access_token="tok-admin", refresh_token="rt", expires_at=future, authorized_at=now, scopes="x"))
    db.commit()


def _add_song_row(db, event, tid, position=1):
    song = Song(event_id=event.id, spotify_track_id=tid, title=f"Song {tid}", artist="A",
                duration_ms=1000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                position_in_playlist=position)
    db.add(song)
    db.commit()
    return song


# --- mock wire format for the two new endpoints (D-103) ---


def test_mock_wire_format_shuffle_and_repeat_endpoints():
    from tests.spotify_mock import SpotifyApiMock

    mock = SpotifyApiMock()
    client = mock.make_client()

    async def go():
        await client.set_shuffle("tok", True)
        await client.set_repeat("tok", "track")
        await client.set_shuffle("tok", False, device_id="dev1")

    _run(go())
    assert mock.calls == [
        "PUT /v1/me/player/shuffle",
        "PUT /v1/me/player/repeat",
        "PUT /v1/me/player/shuffle",
    ]


# --- webapi_action forwards shuffle/repeat ---


class FakeWebClient:
    def __init__(self):
        self.shuffle_calls = []
        self.repeat_calls = []

    async def set_shuffle(self, token, state, device_id=None):
        self.shuffle_calls.append((state, device_id))
        return None

    async def set_repeat(self, token, state, device_id=None):
        self.repeat_calls.append((state, device_id))
        return None


def test_webapi_action_shuffle_and_repeat(db, event):
    _accounts(db)
    client = FakeWebClient()
    r = _run(webapi_action(db, "shuffle", client, 1, {"state": True, "device_id": "dev1"}))
    assert r["ok"] is True
    assert client.shuffle_calls == [(True, "dev1")]
    r = _run(webapi_action(db, "repeat", client, 1, {"state": "context"}))
    assert r["ok"] is True
    assert client.repeat_calls == [("context", None)]


def test_webapi_action_repeat_rejects_invalid_state(db, event):
    _accounts(db)
    client = FakeWebClient()
    r = _run(webapi_action(db, "repeat", client, 1, {"state": "loud"}))
    assert r["ok"] is False and r["error"]["code"] == "bad_args"
    assert client.repeat_calls == []  # no call with an invalid state


# --- route whitelists (D-103) ---


def test_webapi_route_accepts_shuffle_repeat_rejects_unknown(api_client, api_db, monkeypatch):
    import app.routes.admin_playback as mod

    class DummyClient:
        def __init__(self, *a, **kw):
            pass

    monkeypatch.setattr(mod, "SpotifyClient", DummyClient)
    _login_admin(api_client)
    assert api_client.post("/api/admin/playback/webapi/bogus", json={}).status_code == 422  # rejected before any client use
    for action in ("shuffle", "repeat"):
        # accepted by the whitelist -> reaches webapi_action; no playback token seeded -> ok:false no_token, not 422
        r = api_client.post(f"/api/admin/playback/webapi/{action}", json={"args": {"state": True if action == "shuffle" else "off"}})
        assert r.status_code == 200 and r.json()["ok"] is False


def test_daemon_route_whitelists_next_shuffle_loop(api_client, api_db):
    _login_admin(api_client)
    for action in ("next", "set_shuffle", "set_loop"):
        r = api_client.post(f"/api/admin/playback/daemon/1/{action}", json={"args": {}})
        assert r.status_code == 200, action  # reaches daemon_action -> ok:false no_device, not 422
        assert r.json()["error"]["code"] == "no_device"
    assert api_client.post("/api/admin/playback/daemon/1/bogus", json={}).status_code == 422


def test_daemon_route_forwards_new_commands(api_client, api_db, monkeypatch):
    from app.services.playback import hash_token, remember_device_token

    now = datetime.now(timezone.utc)
    dev = PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(now),
                         listener_address="10.0.0.9:9753", spotify_process_status="running",
                         restart_on_exit=1, created_at=to_iso(now))
    api_db.add(dev)
    api_db.commit()
    remember_device_token(dev.id, "tok")
    captured = {}

    class FakeResp:
        status_code = 200

        def json(self):
            return {"ok": True, "state": {}}

    class FakeHttp:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            captured["json"] = json
            return FakeResp()

    import app.services.playback as pb

    monkeypatch.setattr(pb.httpx, "AsyncClient", FakeHttp)
    _login_admin(api_client)
    api_client.post(f"/api/admin/playback/daemon/{dev.id}/next", json={})
    assert captured["json"] == {"command": "next", "args": {}}
    api_client.post(f"/api/admin/playback/daemon/{dev.id}/set_shuffle", json={"args": {"state": True}})
    assert captured["json"] == {"command": "set_shuffle", "args": {"state": True}}
    api_client.post(f"/api/admin/playback/daemon/{dev.id}/set_loop", json={"args": {"mode": "playlist"}})
    assert captured["json"] == {"command": "set_loop", "args": {"mode": "playlist"}}


# --- auto-disable-shuffle route (D-103.5) ---


def test_auto_disable_shuffle_route_persists_and_audits(api_client, api_db):
    _login_admin(api_client)
    assert api_client.get("/api/admin/playback/status").json()["auto_disable_shuffle"] is False
    r = api_client.put("/api/admin/playback/auto-disable-shuffle", json={"enabled": True})
    assert r.status_code == 200 and r.json() == {"ok": True, "auto_disable_shuffle": True}
    assert api_db.get(AppSetting, "auto_disable_shuffle").value == "1"
    assert api_client.get("/api/admin/playback/status").json()["auto_disable_shuffle"] is True
    entries = api_db.execute(select(AuditLog).where(AuditLog.action == "config_change")).scalars().all()
    payload = json.loads(entries[-1].payload_json)
    assert payload["key"] == "auto_disable_shuffle" and payload["new_value"] is True


def test_auto_disable_shuffle_route_requires_monitoring_control(api_client, api_db):
    import json as _json

    from app.auth.passwords import hash_password
    from app.models import Role, User

    api_db.add(Role(name="viewer", display_name="Viewer", permissions=_json.dumps({"monitoring.view": True}), is_default=0, is_admin_role=0))
    api_db.add(User(username="vic", role="viewer", password_hash=hash_password("vic-password-123"), login_disabled=0, created_at=to_iso(datetime.now(timezone.utc))))
    api_db.commit()
    assert api_client.post("/api/auth/login", json={"username": "vic", "password": "vic-password-123"}).status_code == 200
    assert api_client.get("/api/admin/playback/status").status_code == 200  # view allowed
    assert api_client.put("/api/admin/playback/auto-disable-shuffle", json={"enabled": True}).status_code == 403


# --- watchdog auto-disable (D-103.5) ---


class AutoClient:
    """Fake playback client: player state + records set_shuffle calls."""

    def __init__(self, state):
        self.state = state
        self.shuffle_api_calls = []
        self.playlist_calls = 0
        self.items_calls = 0

    async def get_playback_state(self, token):
        return self.state

    async def set_shuffle(self, token, state, device_id=None):
        self.shuffle_api_calls.append(state)
        return None

    async def get_playlist(self, playlist_id, token):
        self.playlist_calls += 1
        return {"snapshot_id": "s", "items": {"total": 1}, "name": "n", "public": True}

    async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
        self.items_calls += 1
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "next": None}


def _state(event, *, shuffle=False, playing=True):
    return {
        "is_playing": playing,
        "shuffle_state": shuffle,
        "repeat_state": "off",
        "device": {"id": "d1"},
        "context": {"uri": f"spotify:playlist:{event.active_playlist_id}"},
        "item": {"id": "t1"},
        "progress_ms": 0,
    }


def _fresh_device(db, shuffle=None):
    now = datetime.now(timezone.utc)
    playback = {"playing": True, "title": "Song t1", "artist": "A"}
    if shuffle is not None:
        playback["shuffle"] = shuffle
    dev = PlaybackDevice(name="pc", device_token_hash="h", last_seen=to_iso(now),
                         spotify_process_status="running", last_report_json=json.dumps({"playback": playback}),
                         restart_on_exit=1, listener_address="10.0.0.9:9753", created_at=to_iso(now))
    db.add(dev)
    db.commit()
    return dev


def _enable_auto_disable(db):
    db.add(AppSetting(key="auto_disable_shuffle", value="1"))
    db.commit()


def _auto_audit_entries(db):
    rows = db.execute(select(AuditLog).where(AuditLog.action == "playback_command")).scalars().all()
    out = []
    for r in rows:
        p = json.loads(r.payload_json)
        if p.get("auto"):
            out.append(p)
    return out


def test_auto_disable_uses_daemon_first(db, event, monkeypatch):
    _accounts(db)
    _add_song_row(db, event, "t1")
    _enable_auto_disable(db)
    _fresh_device(db)
    calls = []

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None):
        calls.append((device_id, action, args))
        return {"ok": True, "state": {}}

    import app.services.playback as pb

    monkeypatch.setattr(pb, "daemon_action", fake_daemon_action)
    client = AutoClient(_state(event, shuffle=True))
    _run(jobs.watchdog_tick(db, client, now=datetime.now(timezone.utc)))
    assert calls == [(1, "set_shuffle", {"state": False})]  # exactly one daemon disable
    assert client.shuffle_api_calls == []  # no Web API fallback needed
    autos = _auto_audit_entries(db)
    assert len(autos) == 1 and autos[0]["channel"] == "daemon" and autos[0]["auto"] is True


def test_auto_disable_falls_back_to_web_api_without_daemon(db, event, monkeypatch):
    _accounts(db)
    _add_song_row(db, event, "t1")
    _enable_auto_disable(db)
    # no device at all -> daemon path unavailable
    import app.services.playback as pb

    async def boom(db_, device_id, action, actor_id, args=None):
        raise AssertionError("daemon_action must not be called without a fresh device")

    monkeypatch.setattr(pb, "daemon_action", boom)
    client = AutoClient(_state(event, shuffle=True))
    _run(jobs.watchdog_tick(db, client, now=datetime.now(timezone.utc)))
    assert client.shuffle_api_calls == [False]  # exactly one Web API call
    autos = _auto_audit_entries(db)
    assert len(autos) == 1 and autos[0]["channel"] == "web_api"


def test_auto_disable_falls_back_when_daemon_answers_not_ok(db, event, monkeypatch):
    _accounts(db)
    _add_song_row(db, event, "t1")
    _enable_auto_disable(db)
    _fresh_device(db)

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None):
        return {"ok": False, "error": {"code": "unsupported_platform"}}

    import app.services.playback as pb

    monkeypatch.setattr(pb, "daemon_action", fake_daemon_action)
    client = AutoClient(_state(event, shuffle=True))
    _run(jobs.watchdog_tick(db, client, now=datetime.now(timezone.utc)))
    assert client.shuffle_api_calls == [False]  # fallback ran exactly once
    autos = _auto_audit_entries(db)
    assert len(autos) == 1 and autos[0]["channel"] == "web_api"


def test_auto_disable_detects_daemon_shuffle_source(db, event, monkeypatch):
    _accounts(db)
    _add_song_row(db, event, "t1")
    _enable_auto_disable(db)
    _fresh_device(db, shuffle=True)  # fresh daemon report says shuffle on, Web API says off
    calls = []

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None):
        calls.append(action)
        return {"ok": True}

    import app.services.playback as pb

    monkeypatch.setattr(pb, "daemon_action", fake_daemon_action)
    client = AutoClient(_state(event, shuffle=False))
    _run(jobs.watchdog_tick(db, client, now=datetime.now(timezone.utc)))
    assert calls == ["set_shuffle"]
    assert client.shuffle_api_calls == []


def test_auto_disable_zero_calls_when_shuffle_off(db, event, monkeypatch):
    _accounts(db)
    _add_song_row(db, event, "t1")
    _enable_auto_disable(db)
    _fresh_device(db, shuffle=False)

    async def boom(db_, device_id, action, actor_id, args=None):
        raise AssertionError("no disable call without an active shuffle")

    import app.services.playback as pb

    monkeypatch.setattr(pb, "daemon_action", boom)
    client = AutoClient(_state(event, shuffle=False))
    _run(jobs.watchdog_tick(db, client, now=datetime.now(timezone.utc)))
    assert client.shuffle_api_calls == []
    assert _auto_audit_entries(db) == []


def test_auto_disable_zero_calls_when_flag_off(db, event, monkeypatch):
    _accounts(db)
    _add_song_row(db, event, "t1")
    # flag not set
    _fresh_device(db)
    client = AutoClient(_state(event, shuffle=True))
    _run(jobs.watchdog_tick(db, client, now=datetime.now(timezone.utc)))
    assert client.shuffle_api_calls == []
    assert _auto_audit_entries(db) == []


# --- route fixtures (same pattern as the other API test modules) ---

import pathlib as _pl  # noqa: E402

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-shuffle-control.db"
for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-shuffle-control.db{_suffix}")
    if _p.exists():
        _p.unlink()

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine as _ce  # noqa: E402
from sqlalchemy.orm import sessionmaker as _sm  # noqa: E402

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Event as _Event, User as _User  # noqa: E402


@pytest.fixture()
def api_db():
    for suffix in ("", "-wal", "-shm"):
        p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-shuffle-control-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = _ce(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-shuffle-control-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = _sm(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    from tests.conftest import seed_roles

    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(_User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(_Event(
        name="LAN", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=1)),
        status="active", active_playlist_id="playlist123", timezone="UTC", created_at=to_iso(now),
        location_lat=52.5, location_lng=13.4,
    ))
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def api_client(api_db):
    app = create_app()

    def override_get_db():
        yield api_db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _login_admin(c):
    r = c.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200


# --- C5: immediate shuffle auto-disable on a fresh daemon heartbeat ---


def _hb_device(api_db, age_sec: float = 0.0):
    now = datetime.now(timezone.utc)
    dev = PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(now - timedelta(seconds=age_sec)),
                         spotify_process_status="running", last_report_json=json.dumps({"playback": {"playing": True, "title": "Song t1", "artist": "A"}}),
                         restart_on_exit=1, listener_address="10.0.0.9:9753", created_at=to_iso(now))
    api_db.add(dev)
    api_db.commit()
    return dev


def _hb(api_client, shuffle):
    return api_client.post(
        "/api/device/heartbeat",
        json={"playback": {"playing": True, "title": "Song t1", "artist": "A", "shuffle": shuffle}, "audio_devices": []},
        headers={"X-Device-Token": "tok"},
    )


def test_c5_heartbeat_shuffle_true_triggers_background_disable(api_client, api_db, monkeypatch):
    """(a) route half: a fresh heartbeat with shuffle=true and the flag on asks for the
    immediate background disable (in-flight-guarded, non-blocking)."""
    _enable_auto_disable(api_db)
    _hb_device(api_db)
    fired = []
    monkeypatch.setattr(jobs, "request_shuffle_disable", lambda: fired.append(1) or True)
    r = _hb(api_client, shuffle=True)
    assert r.status_code == 200
    assert fired == [1]


def test_c5_disable_active_shuffle_uses_daemon_channel_first(db, event, monkeypatch):
    """(a) core half: fresh device -> set_shuffle over the daemon channel (mocked),
    audit-logged with channel=daemon, no Web API call."""
    import app.services.playback as pb

    _accounts(db)
    dev = _fresh_device(db, shuffle=True)
    calls = []

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None):
        calls.append((device_id, action, args))
        return {"ok": True, "state": {}}

    monkeypatch.setattr(pb, "daemon_action", fake_daemon_action)
    client = AutoClient(_state(event, shuffle=False))
    assert _run(jobs.disable_active_shuffle(db, client, "tok-pb", datetime.now(timezone.utc))) is True
    assert calls == [(dev.id, "set_shuffle", {"state": False})]
    assert client.shuffle_api_calls == []
    autos = _auto_audit_entries(db)
    assert len(autos) == 1 and autos[0]["channel"] == "daemon" and autos[0]["auto"] is True


def test_c5_disable_active_shuffle_web_api_fallback_when_daemon_stale(db, event, monkeypatch):
    """(b): daemon not fresh -> Web API fallback with the playback token + audit."""
    import app.services.playback as pb

    _accounts(db)
    dev = _fresh_device(db, shuffle=True)
    dev.last_seen = to_iso(datetime.now(timezone.utc) - timedelta(seconds=600))
    db.commit()

    async def boom(db_, device_id, action, actor_id, args=None):
        raise AssertionError("daemon_action must not be called for a stale device")

    monkeypatch.setattr(pb, "daemon_action", boom)
    client = AutoClient(_state(event, shuffle=False))
    assert _run(jobs.disable_active_shuffle(db, client, "tok-pb", datetime.now(timezone.utc))) is True
    assert client.shuffle_api_calls == [False]
    autos = _auto_audit_entries(db)
    assert len(autos) == 1 and autos[0]["channel"] == "web_api"


def test_c5_no_trigger_when_flag_off(api_client, api_db, monkeypatch):
    """(c): global auto_disable_shuffle flag off -> heartbeat with shuffle=true does
    not even ask for the background disable."""
    _hb_device(api_db)
    fired = []
    monkeypatch.setattr(jobs, "request_shuffle_disable", lambda: fired.append(1) or True)
    r = _hb(api_client, shuffle=True)
    assert r.status_code == 200
    assert fired == []
    assert jobs.shuffle_disable_due(api_db) is False


def test_c5_repeated_shuffle_beats_throttled_to_30s(api_client, api_db, monkeypatch):
    """(d): repeated beats with shuffle=true fire the immediate action only on the
    transition / at most once per 30 s (marker last_shuffle_disable_attempt)."""
    _enable_auto_disable(api_db)
    _hb_device(api_db)
    fired = []
    monkeypatch.setattr(jobs, "request_shuffle_disable", lambda: fired.append(1) or True)
    assert _hb(api_client, shuffle=True).status_code == 200
    assert fired == [1]
    # a recent attempt marker blocks the next beat
    api_db.add(AppSetting(key="last_shuffle_disable_attempt", value=to_iso(datetime.now(timezone.utc))))
    api_db.commit()
    assert _hb(api_client, shuffle=True).status_code == 200
    assert fired == [1], f"must not fire again within 30 s: {fired}"
    # marker older than 30 s -> fires again
    api_db.get(AppSetting, "last_shuffle_disable_attempt").value = to_iso(datetime.now(timezone.utc) - timedelta(seconds=31))
    api_db.commit()
    assert _hb(api_client, shuffle=True).status_code == 200
    assert fired == [1, 1]
    # shuffle=false -> no trigger at all
    api_db.get(AppSetting, "last_shuffle_disable_attempt").value = to_iso(datetime.now(timezone.utc) - timedelta(seconds=600))
    api_db.commit()
    assert _hb(api_client, shuffle=False).status_code == 200
    assert fired == [1, 1]
