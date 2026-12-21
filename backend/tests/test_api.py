"""REST API tests (ANF-054, ANF-120..129): auth, roles, lockdown, heartbeat.

Spotify is never called: the client is replaced by a fake.
"""

import os
# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")

import sys
from datetime import datetime, timedelta, timezone
import json as _json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-api.db"
import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-api.db{_suffix}")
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
        p = pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-api-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-api-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    from tests.conftest import seed_roles  # noqa: F401  (conftest path insert)

    seed_roles(session)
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
    api_db.add(EventConfig(event_id=event.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8, bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0, budget_reset_mode="additive", sunrise_source="sunrise"))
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
    r = client.post("/api/auth/password", json={"old_password": "wrong", "new_password": "new-password-123", "new_password_repeat": "new-password-123"})
    assert r.status_code == 403  # ANF-129
    r = client.post("/api/auth/password", json={"old_password": "bob-password-123", "new_password": "new-password-123"})
    assert r.status_code == 422  # missing repeat
    r = client.post("/api/auth/password", json={"old_password": "bob-password-123", "new_password": "new-password-123", "new_password_repeat": "different-123"})
    assert r.status_code == 422
    assert "stimmen nicht" in r.json()["error"]["message"]
    r = client.post("/api/auth/password", json={"old_password": "bob-password-123", "new_password": "short", "new_password_repeat": "short"})
    assert r.status_code == 422
    assert "mindestens 8 Zeichen" in r.json()["error"]["message"]
    r = client.post("/api/auth/password", json={"old_password": "bob-password-123", "new_password": "new-password-123", "new_password_repeat": "new-password-123"})
    assert r.status_code == 200
    client.cookies.clear()
    assert _login(client, "bob", "bob-password-123").status_code == 401
    assert _login(client, "bob", "new-password-123").status_code == 200


def test_device_heartbeat_auth(client, api_db, seeded):
    api_db.add(PlaybackDevice(name="pc", device_token_hash=hash_token("secret-token"), created_at=to_iso(datetime.now(timezone.utc))))
    api_db.commit()
    r = client.post("/api/device/heartbeat", json={}, headers={"X-Device-Token": "wrong"})
    assert r.status_code == 401
    # light beat without playback field is rejected (PLA-023)
    r = client.post("/api/device/heartbeat", json={"spotify_process_status": "running", "listener_address": "192.168.1.5:9753"}, headers={"X-Device-Token": "secret-token"})
    assert r.status_code == 422
    # light beat with playback but without heavy fields asks for the heavy payload via 409
    r = client.post("/api/device/heartbeat", json={"spotify_process_status": "running", "playback": {"playing": True, "title": "T", "artist": "A", "position_ms": 5}, "listener_address": "192.168.1.5:9753"}, headers={"X-Device-Token": "secret-token"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "heavy_payload_requested"
    # full beat accepted
    r = client.post("/api/device/heartbeat", json={"spotify_process_status": "running", "playback": {"playing": True, "title": "T", "artist": "A", "position_ms": 5}, "listener_address": "192.168.1.5:9753", "audio_devices": [{"id": "d1", "name": "Spk", "is_default": True}], "default_device": "d1"}, headers={"X-Device-Token": "secret-token"})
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


def test_intl_link_submit_does_not_500(client, seeded):
    _login(client, "bob", "bob-password-123")
    # invalid link type must be a clean 422, never a 500
    r = client.post("/api/me/songs", json={"link": "https://open.spotify.com/album/1DFixLWuPkv3KT3TnV35m3"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "bad_link"


def test_roles_crud_and_protection(client, seeded):
    _login(client, "admin", "admin-password-123")
    r = client.get("/api/admin/roles")
    assert r.status_code == 200
    names = {r_["name"] for r_ in r.json()["roles"]}
    assert {"admin", "playlist_manager", "user"} <= names
    # create custom role
    r = client.post("/api/admin/roles", json={"name": "dj", "display_name": "DJ", "permissions": {"playlist.edit": True}})
    assert r.status_code == 201
    # exactly one default role
    r = client.put("/api/admin/roles/dj", json={"is_default": True})
    assert r.status_code == 200
    roles = client.get("/api/admin/roles").json()["roles"]
    assert sum(1 for x in roles if x["is_default"]) == 1
    assert next(x for x in roles if x["is_default"])["name"] == "dj"
    # admin role cannot be deleted and keeps all permissions
    assert client.delete("/api/admin/roles/admin").status_code == 409
    admin_role = next(x for x in client.get("/api/admin/roles").json()["roles"] if x["name"] == "admin")
    assert admin_role["is_admin_role"] is True
    assert all(admin_role["permissions"].values())
    # role in use cannot be deleted
    assert client.delete("/api/admin/roles/user").status_code == 409
    # default role cannot be deleted either
    assert client.delete("/api/admin/roles/dj").status_code == 409
    # set default back to user, then delete dj works
    assert client.put("/api/admin/roles/user", json={"is_default": True}).status_code == 200
    assert client.delete("/api/admin/roles/dj").status_code == 200


def test_user_delete_last_admin_409(client, seeded):
    _login(client, "admin", "admin-password-123")
    r = client.delete(f"/api/admin/users/{seeded['admin'].id}")
    assert r.status_code == 409
    r = client.delete(f"/api/admin/users/{seeded['user'].id}")
    assert r.status_code == 200


def test_display_name_flow(client, seeded):
    _login(client, "bob", "bob-password-123")
    r = client.put("/api/me/profile", json={"display_name": "Bobby"})
    assert r.status_code == 200
    assert client.get("/api/auth/me").json()["display_name"] == "Bobby"
    _login(client, "admin", "admin-password-123")
    r = client.put(f"/api/admin/users/{seeded['user'].id}", json={"display_name": ""})
    assert r.status_code == 200
    users = client.get("/api/admin/users").json()["users"]
    bob = next(u for u in users if u["username"] == "bob")
    assert bob["display_name"] is None  # fallback to username


def test_e4_create_user_with_and_without_display_name(client, seeded):
    # E4: POST /api/admin/users honors display_name; without it -> None
    _login(client, "admin", "admin-password-123")
    r = client.post("/api/admin/users", json={"username": "carol", "password": "password-123", "password_repeat": "password-123", "display_name": "Carol C"})
    assert r.status_code == 201, r.text
    assert r.json()["display_name"] == "Carol C"
    users = client.get("/api/admin/users").json()["users"]
    carol = next(u for u in users if u["username"] == "carol")
    assert carol["display_name"] == "Carol C"
    # blank display_name -> None (same rule as update_user)
    r = client.post("/api/admin/users", json={"username": "dave", "password": "password-123", "password_repeat": "password-123", "display_name": "   "})
    assert r.status_code == 201 and r.json()["display_name"] is None
    # no display_name field at all -> None
    r = client.post("/api/admin/users", json={"username": "erin", "password": "password-123", "password_repeat": "password-123"})
    assert r.status_code == 201 and r.json()["display_name"] is None


def test_e4_create_and_update_role_with_display_name(client, seeded):
    # E4: role creation/update with display_name works end to end
    _login(client, "admin", "admin-password-123")
    r = client.post("/api/admin/roles", json={"name": "dj2", "display_name": "DJ Zwei", "permissions": {}})
    assert r.status_code == 201 and r.json()["display_name"] == "DJ Zwei", r.text
    r = client.put("/api/admin/roles/dj2", json={"display_name": "DJ Two"})
    assert r.status_code == 200 and r.json()["display_name"] == "DJ Two"
    roles = client.get("/api/admin/roles").json()["roles"]
    dj2 = next(x for x in roles if x["name"] == "dj2")
    assert dj2["display_name"] == "DJ Two"


def test_event_delete_only_non_active(client, seeded):
    _login(client, "admin", "admin-password-123")
    assert client.delete(f"/api/admin/events/{seeded['event'].id}").status_code == 409  # active


def test_token_refresh_on_expiry(client, api_db, seeded, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone

    from app.models import SpotifyAccount
    from app.services.playback import get_valid_token
    from app.timeutil import to_iso

    acc = SpotifyAccount(account="playback", access_token="old", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) - timedelta(minutes=5)), authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    api_db.add(acc)
    api_db.commit()

    class FakeClient:
        async def refresh_token(self, rt, cid, secret):
            return {"access_token": "new-token", "expires_in": 3600}

    token = asyncio.run(get_valid_token(api_db, "playback", FakeClient()))
    assert token == "new-token"
    assert api_db.execute(__import__("sqlalchemy").select(SpotifyAccount).where(SpotifyAccount.account == "playback")).scalar_one().access_token == "new-token"


def test_search_during_quota_cooldown_returns_503(client, api_db, seeded):
    """MOD-380/D-075: /api/search during an active quota cooldown -> 503 quota_cooldown
    with the German 'temporarily unavailable' message (never a 502)."""
    from app.models import SpotifyAccount
    from app.spotify.quota import cooldowns

    now = datetime.now(timezone.utc)
    acc = SpotifyAccount(account="admin", access_token="tok", refresh_token="rt", expires_at=to_iso(now + timedelta(hours=1)), authorized_at=to_iso(now), scopes="x")
    api_db.add(acc)
    api_db.commit()
    _login(client, "bob", "bob-password-123")
    cooldowns.mark("search", 3600)
    try:
        r = client.get("/api/search?q=abc")
        assert r.status_code == 503
        body = r.json()
        assert body["error"]["code"] == "quota_cooldown"
        assert "Suche vorübergehend nicht verfügbar" in body["error"]["message"]
        assert "~60 Min." in body["error"]["message"]
    finally:
        cooldowns.reset()


def test_public_queue_and_admin_playlist_carry_added_at(client, api_db, seeded):
    """B1: every public queue row carries the Song.added_at ISO timestamp, and the
    admin playlist rows keep sending added_at for the second "Hinzugefuegt von" line."""
    from app.models import Song

    now = datetime.now(timezone.utc)
    added = to_iso(now - timedelta(minutes=7))
    song = Song(event_id=seeded["event"].id, spotify_track_id="c" * 22, title="C", artist="Z",
                duration_ms=1000, added_by_user_id=seeded["user"].id, added_at=added, position_in_playlist=1)
    api_db.add(song)
    api_db.commit()
    pub = client.get("/api/public/status")
    assert pub.status_code == 200
    q = pub.json()["queue"]
    assert len(q) == 1 and q[0]["added_at"] == added
    _login(client, "admin", "admin-password-123")
    r = client.get("/api/admin/playlist")
    assert r.status_code == 200
    rows = {s["id"]: s for s in r.json()["songs"]}
    assert rows[song.id]["added_at"] == added


def test_me_overview_lists_removed_own_songs_with_flag_and_null_position(client, api_db, seeded):
    """R5/B4: /api/me/overview lists the user's own removed songs too - removed=true,
    position=null, appended after the active songs (same shape as the public queue)."""
    from app.models import Song

    now = datetime.now(timezone.utc)
    active = Song(event_id=seeded["event"].id, spotify_track_id="a" * 22, title="Aktiv", artist="Z",
                  duration_ms=1000, added_by_user_id=seeded["user"].id, added_at=to_iso(now), position_in_playlist=1)
    removed = Song(event_id=seeded["event"].id, spotify_track_id="r" * 22, title="Weg", artist="Z",
                   duration_ms=2000, added_by_user_id=seeded["user"].id, added_at=to_iso(now - timedelta(minutes=5)),
                   position_in_playlist=2, removed_at=to_iso(now - timedelta(minutes=1)))
    api_db.add_all([active, removed])
    api_db.commit()
    _login(client, "bob", "bob-password-123")
    r = client.get("/api/me/overview")
    assert r.status_code == 200
    songs = r.json()["songs"]
    assert [s["title"] for s in songs] == ["Aktiv", "Weg"]  # active first, removed appended
    assert songs[0]["removed"] is False and songs[0]["position"] == 1
    assert songs[1]["removed"] is True and songs[1]["position"] is None and songs[1]["removed_at"] is not None


def test_role_badges_carry_display_name_not_internal_name(client, api_db, seeded):
    """B3: queue/admin rows expose added_by_role_display_name (Role.display_name) next to
    the internal added_by_role; the internal name stays for comparisons."""
    from app.models import Song

    now = datetime.now(timezone.utc)
    song = Song(event_id=seeded["event"].id, spotify_track_id="d" * 22, title="D", artist="Z",
                duration_ms=1000, added_by_user_id=seeded["pm"].id, added_at=to_iso(now), position_in_playlist=1)
    api_db.add(song)
    api_db.commit()
    pub = client.get("/api/public/status").json()
    q = pub["queue"][0]
    assert q["added_by_role"] == "playlist_manager"  # internal name kept for comparisons
    assert q["added_by_role_display_name"] == "Playlist-Manager"  # badge shows the display name
    _login(client, "admin", "admin-password-123")
    rows = {s["id"]: s for s in client.get("/api/admin/playlist").json()["songs"]}
    assert rows[song.id]["added_by_role"] == "playlist_manager"
    assert rows[song.id]["added_by_role_display_name"] == "Playlist-Manager"


def test_admin_playlist_cover_and_display_fallback(client, api_db, seeded):
    """MOD-383 (T1): admin playlist rows carry cover_url from the TrackCache and use the
    DB-only display fallback (Song -> TrackCache -> raw id); no Spotify call without token."""
    from app.models import Song, TrackCache

    now = datetime.now(timezone.utc)
    song = Song(event_id=seeded["event"].id, spotify_track_id="t9", title="t9", artist="", duration_ms=0,
                added_by_user_id=None, added_at=to_iso(now), position_in_playlist=1)
    api_db.add(song)
    api_db.add(TrackCache(spotify_track_id="t9", title="AdminCache", artist="AdminBand", duration_ms=60000, cover_url="http://img/t9", fetched_at=to_iso(now)))
    api_db.commit()
    _login(client, "admin", "admin-password-123")
    r = client.get("/api/admin/playlist")
    assert r.status_code == 200
    rows = {s["id"]: s for s in r.json()["songs"]}
    row = rows[song.id]
    assert row["title"] == "AdminCache" and row["artist"] == "AdminBand" and row["duration_ms"] == 60000
    assert row["cover_url"] == "http://img/t9"


def test_remove_song_uris_payload_on_admin_and_me_routes(client, api_db, seeded, monkeypatch):
    """T1 regression: both DELETE song routes (admin + "Meine Übersicht") must send
    the current {"uris": [...]} body - never the legacy tracks[] format (Spotify 400)."""
    from app.models import Song

    now = datetime.now(timezone.utc)
    song_admin = Song(event_id=seeded["event"].id, spotify_track_id="a" * 22, title="A", artist="X",
                      duration_ms=1000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=1)
    song_user = Song(event_id=seeded["event"].id, spotify_track_id="b" * 22, title="B", artist="Y",
                     duration_ms=1000, added_by_user_id=seeded["user"].id, added_at=to_iso(now), position_in_playlist=2)
    api_db.add_all([song_admin, song_user])
    api_db.commit()

    captured = []

    class FakeSpotify:
        async def get_playlist(self, playlist_id, token):
            return {"snapshot_id": "snap-1"}

        async def remove_items(self, playlist_id, uris, snapshot_id, token):
            captured.append({"uris": list(uris), "snapshot_id": snapshot_id})
            return {"snapshot_id": "snap-2"}

    async def fake_token(db, account, client=None):
        return "tok"

    import app.routes.admin_playlist as ap
    import app.routes.user as up
    import app.services.playback as playback

    monkeypatch.setattr(ap, "SpotifyClient", lambda: FakeSpotify())
    monkeypatch.setattr(ap, "get_valid_token", fake_token)
    monkeypatch.setattr(up, "SpotifyClient", lambda: FakeSpotify())
    monkeypatch.setattr(playback, "get_valid_token", fake_token)  # user.py imports it lazily

    _login(client, "admin", "admin-password-123")
    r = client.delete(f"/api/admin/playlist/songs/{song_admin.id}")
    assert r.status_code == 200, r.text
    client.cookies.clear()
    _login(client, "bob", "bob-password-123")
    r = client.delete(f"/api/me/songs/{song_user.id}")
    assert r.status_code == 200, r.text
    assert captured == [
        {"uris": [f"spotify:track:{song_admin.spotify_track_id}"], "snapshot_id": "snap-1"},
        {"uris": [f"spotify:track:{song_user.spotify_track_id}"], "snapshot_id": "snap-1"},
    ]


# --- T2: granular permission matrix - one 403-without / 200-with case per permission ---

PERMISSION_CASES = [
    # (permission, method, path template, json payload template)
    ("events.view", "GET", "/api/admin/events", None),
    ("events.manage", "PUT", "/api/admin/events/{eid}/config", {}),
    ("users.view", "GET", "/api/admin/users", None),
    ("users.edit", "PUT", "/api/admin/users/{uid}", {"display_name": "PermCheck"}),
    ("users.lock", "PUT", "/api/admin/users/{uid}/login-disabled", {"disabled": False}),
    ("users.manage", "POST", "/api/admin/users", {"username": "{cname}", "password": "password-123", "password_repeat": "password-123"}),
    ("playlist.view", "GET", "/api/admin/playlist", None),
    ("playlist.edit", "PUT", "/api/admin/playlist/songs/{sid}/unassign", None),
    ("playlist.sync", "POST", "/api/admin/playlist/sync", {}),  # block 4
    ("playlist.shuffle", "POST", "/api/admin/playlist/shuffle", {}),
    ("playlist.reorder", "PUT", "/api/admin/playlist/reorder", {"song_id": "{sid}", "new_position": 1}),
    ("users.budget.correct", "PUT", "/api/admin/users/{uid}/budget-correction", {"delta_sec": 60, "comment": "t2-test"}),
    ("users.gaming.confirm", "POST", "/api/admin/gaming-sessions", {"user_ids": ["{uid}"]}),
    ("monitoring.view", "GET", "/api/admin/playback/status", None),
    ("monitoring.control", "POST", "/api/admin/playback/webapi/pause", {"args": {}}),
    ("controls.volume", "GET", "/api/admin/playback/volume-channel", None),
    ("logs.audit.view", "GET", "/api/admin/audit", None),  # B5: renamed from audit.view
    ("stats.view", "GET", "/api/admin/stats/live", None),
    ("stats.export", "GET", "/api/admin/events/{eid}/export?format=json", None),  # export gated by its own permission, not stats.view
    ("device.manage", "GET", "/api/admin/devices", None),
    ("spotify.auth", "GET", "/api/admin/spotify/status", None),
    ("roles.manage", "GET", "/api/admin/roles", None),
    ("users.lockdown", "PUT", "/api/admin/lockdown", {"enabled": False}),
    ("logs.backend.view", "GET", "/api/admin/logs/backend", None),  # D-106
    ("logs.daemon.view", "GET", "/api/admin/logs/daemon", None),  # D-106
    ("plugins.manage", "GET", "/api/admin/plugins/", None),  # PLG-ANF-009
]


def test_permission_matrix_403_without_200_with(client, api_db, seeded, monkeypatch):
    from app.models import PERMISSIONS, Role, Song

    assert set(PERMISSION_CASES[i][0] for i in range(len(PERMISSION_CASES))) == set(PERMISSIONS)
    now = datetime.now(timezone.utc)
    song = Song(event_id=seeded["event"].id, spotify_track_id="c" * 22, title="C", artist="Z",
                duration_ms=1000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=1)
    api_db.add(song)
    api_db.commit()
    ctx = {"eid": seeded["event"].id, "uid": seeded["user"].id, "sid": song.id, "uname": "permuser0"}

    class FakeSpotify:
        async def get_playlist(self, playlist_id, token):
            return {"snapshot_id": "snap-1"}

        async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
            return {"items": [], "total": 0, "limit": limit, "offset": offset, "next": None}

        async def reorder_items(self, *a, **k):
            return {"snapshot_id": "snap-2"}

        async def replace_items(self, *a, **k):
            return {"snapshot_id": "snap-3"}

        async def add_items(self, *a, **k):
            return {"snapshot_id": "snap-4"}

    async def fake_token(db, account, client=None):
        return "tok"

    import app.routes.admin_playlist as ap

    monkeypatch.setattr(ap, "SpotifyClient", lambda: FakeSpotify())
    monkeypatch.setattr(ap, "get_valid_token", fake_token)

    import json as _json

    for i, (perm, method, path_tpl, payload_tpl) in enumerate(PERMISSION_CASES):
        path = path_tpl.format(**ctx)
        payload = None
        if payload_tpl is not None:
            raw = _json.dumps(payload_tpl)
            for key, val in {**ctx, "uname": f"permuser{i}", "cname": f"created{i}"}.items():
                raw = raw.replace("{" + key + "}", str(val))
            payload = _json.loads(raw)
        # without the permission: plain user role -> 403
        _login(client, "bob", "bob-password-123")
        r = client.request(method, path, json=payload)
        assert r.status_code == 403, f"{perm}: expected 403 without permission, got {r.status_code} ({path})"
        client.cookies.clear()
        # role with exactly this one permission -> 200
        role_name = f"perm{i}"
        api_db.add(Role(name=role_name, display_name=role_name, permissions=_json.dumps({perm: True}), is_default=0, is_admin_role=0))
        uname = f"permuser{i}"
        api_db.add(User(username=uname, role=role_name, password_hash=hash_password("password-123"), login_disabled=0, created_at=to_iso(now)))
        api_db.commit()
        assert _login(client, uname, "password-123").status_code == 200
        if perm == "stats.export":
            # ANF-084 blocks the export of a still-running event with 403 even with the
            # permission - finish the event so the with-permission call can reach 200
            from app.models import Event as _Event

            ev = api_db.get(_Event, seeded["event"].id)
            ev.status = "finished"
            api_db.commit()
        r = client.request(method, path, json=payload)
        assert r.status_code in (200, 201), f"{perm}: expected 200/201 with permission, got {r.status_code}: {r.text[:200]} ({path})"
        client.cookies.clear()


def test_auth_me_returns_effective_permissions(client, seeded):
    from app.models import PERMISSIONS

    # the login response carries the permissions too (frontend derives tabs from it)
    r = _login(client, "admin", "admin-password-123")
    assert set(r.json()["permissions"].keys()) == set(PERMISSIONS) and all(r.json()["permissions"].values())
    client.cookies.clear()
    _login(client, "admin", "admin-password-123")
    perms = client.get("/api/auth/me").json()["permissions"]
    assert set(perms.keys()) == set(PERMISSIONS)
    assert all(perms.values()), "admin role resolves to all permissions true"
    client.cookies.clear()
    _login(client, "bob", "bob-password-123")
    perms = client.get("/api/auth/me").json()["permissions"]
    assert set(perms.keys()) == set(PERMISSIONS)
    assert not any(perms.values()), "plain user role has no permissions"
    client.cookies.clear()
    _login(client, "pam", "pam-password-123")
    perms = client.get("/api/auth/me").json()["permissions"]
    assert perms["playlist.view"] and perms["playlist.edit"] and perms["playlist.shuffle"] and perms["playlist.reorder"]
    assert perms["users.budget.correct"] and perms["users.gaming.confirm"]
    assert not perms["users.view"] and not perms["logs.audit.view"] and not perms["events.view"]


def test_audit_override_filter_and_is_override_flag(client, api_db, seeded):
    """T4: GET /api/admin/audit supports override=true, every entry carries
    is_override, and the action filter list comes from the backend ACTIONS."""
    from app.services import audit as audit_svc

    _login(client, "admin", "admin-password-123")
    e1 = audit_svc.log_action(api_db, "song_add", {"song_id": 1}, actor_user_id=seeded["admin"].id)
    e2 = audit_svc.log_action(api_db, "song_remove_override", {"song_id": 2}, actor_user_id=seeded["admin"].id, comment="manuell")
    e3 = audit_svc.log_action(api_db, "config_change", {"key": "x"}, actor_user_id=seeded["admin"].id, comment="notiz")
    api_db.commit()
    r = client.get("/api/admin/audit")
    assert r.status_code == 200
    data = r.json()
    assert set(data["actions"]) == set(audit_svc.ACTIONS)
    assert "song_remove_override" in data["actions"] and "playlist_shuffle" in data["actions"]
    flags = {e["id"]: e["is_override"] for e in data["entries"]}
    assert flags[e1.id] is False and flags[e2.id] is True and flags[e3.id] is True
    r = client.get("/api/admin/audit?override=true")
    ids = {e["id"] for e in r.json()["entries"]}
    assert e2.id in ids and e3.id in ids and e1.id not in ids
    r = client.get("/api/admin/audit?override=false")
    assert e1.id in {e["id"] for e in r.json()["entries"]}


# --- D-452 + D-622: per-user theme as an enabled theme plugin id ---

REPO_BUILTIN_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "plugins", "builtin"))


@pytest.fixture()
def builtin_themes(monkeypatch):
    """D-622: point the plugin storage at the repo's builtin plugins (theme-*)."""
    from app.config import get_settings
    from app.plugins import admin_routes

    monkeypatch.setenv("PLUGINS_BUILTIN_DIR", REPO_BUILTIN_DIR)
    get_settings.cache_clear()
    admin_routes.reset_loader()
    yield
    get_settings.cache_clear()
    admin_routes.reset_loader()


def test_theme_endpoint_validation_and_me(client, seeded, builtin_themes):
    _login(client, "bob", "bob-password-123")
    # default is the theme-dark plugin
    assert client.get("/api/auth/me").json()["theme"] == "theme-dark"
    r = client.put("/api/me/theme", json={"theme": "theme-light"})
    assert r.status_code == 200 and r.json()["theme"] == "theme-light"
    assert client.get("/api/auth/me").json()["theme"] == "theme-light"
    r = client.put("/api/me/theme", json={"theme": "theme-black"})
    assert r.status_code == 200 and client.get("/api/auth/me").json()["theme"] == "theme-black"
    # invalid values are a 422 and leave the stored theme unchanged
    r = client.put("/api/me/theme", json={"theme": "blue"})
    assert r.status_code == 422
    # legacy names are rejected now (migration moved them to plugin ids)
    r = client.put("/api/me/theme", json={"theme": "light"})
    assert r.status_code == 422
    assert client.get("/api/auth/me").json()["theme"] == "theme-black"


def test_theme_fallback_without_builtin_dir(client, seeded):
    """D-622: without the builtin plugins only the theme-dark fallback is valid."""
    _login(client, "bob", "bob-password-123")
    r = client.put("/api/me/theme", json={"theme": "theme-dark"})
    assert r.status_code == 200
    assert client.put("/api/me/theme", json={"theme": "theme-light"}).status_code == 422


def test_theme_requires_login(client, seeded):
    assert client.put("/api/me/theme", json={"theme": "theme-dark"}).status_code == 401


def test_d622_theme_migration_legacy_names(api_db):
    """D-622/THEME-2: legacy users.theme values light|dark|black become theme-*."""
    from app.db import _migrate
    from sqlalchemy import create_engine, text

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with engine.connect() as conn:
        conn.execute(text(
            "INSERT INTO users (username, role, password_hash, login_disabled, display_name, theme, features_visible, created_at) "
            "VALUES ('a', 'user', 'x', 0, NULL, 'light', 1, 'now'), ('b', 'user', 'x', 0, NULL, 'dark', 1, 'now'), "
            "('c', 'user', 'x', 0, NULL, 'black', 1, 'now'), ('d', 'user', 'x', 0, NULL, 'theme-dark', 1, 'now')"
        ))
        conn.commit()
    _migrate(engine)
    with engine.connect() as conn:
        rows = dict(conn.execute(text("SELECT username, theme FROM users")).all())
    assert rows == {"a": "theme-light", "b": "theme-dark", "c": "theme-black", "d": "theme-dark"}
    _migrate(engine)  # idempotent
    with engine.connect() as conn:
        rows = dict(conn.execute(text("SELECT username, theme FROM users")).all())
    assert rows["a"] == "theme-light"


# --- D-603: per-user feature-icon visibility (persisted like the theme) ---


def test_features_visible_endpoint_and_me(client, seeded):
    _login(client, "bob", "bob-password-123")
    # default is visible
    assert client.get("/api/auth/me").json()["features_visible"] is True
    r = client.put("/api/me/features-visible", json={"features_visible": False})
    assert r.status_code == 200 and r.json()["features_visible"] is False
    assert client.get("/api/auth/me").json()["features_visible"] is False
    r = client.put("/api/me/features-visible", json={"features_visible": True})
    assert r.status_code == 200 and client.get("/api/auth/me").json()["features_visible"] is True
    # invalid values are a 422 and leave the stored value unchanged
    r = client.put("/api/me/features-visible", json={"features_visible": "yes"})
    assert r.status_code == 422
    assert client.get("/api/auth/me").json()["features_visible"] is True


def test_features_visible_requires_login(client, seeded):
    assert client.put("/api/me/features-visible", json={"features_visible": False}).status_code == 401


# --- D-536: complete flag per track (coverage == 1.0, daemon mode only) ---


def _seed_recording(api_db, event, track_id, blocks, duration_ms, status="complete", plays=None, pending=None):
    from app.models import TrackWaveformRecording

    now = to_iso(datetime.now(timezone.utc))
    row = api_db.execute(select(TrackWaveformRecording).where(
        TrackWaveformRecording.event_id == event.id, TrackWaveformRecording.spotify_track_id == track_id
    )).scalar_one_or_none()
    if row is None:
        row = TrackWaveformRecording(event_id=event.id, spotify_track_id=track_id, created_at=now)
        api_db.add(row)
    row.seconds = _json.dumps({str(i): [0.5, 0.5] for i in blocks})
    row.duration_ms = duration_ms
    row.status = status
    row.block_ms = 100
    row.updated_at = now
    if plays is not None:
        row.recording_plays = plays
    if pending is not None:
        row.revalidation_pending = pending
    api_db.commit()


def test_d536_public_waveforms_complete_map(client, api_db, seeded):
    from app.models import Song

    event = seeded["event"]
    now = to_iso(datetime.now(timezone.utc))
    api_db.add(Song(event_id=event.id, spotify_track_id="t-full", title="Voll", artist="A", duration_ms=10000,
                    added_by_user_id=None, added_at=now, position_in_playlist=1))
    api_db.add(Song(event_id=event.id, spotify_track_id="t-gap", title="Lücke", artist="B", duration_ms=10000,
                    added_by_user_id=None, added_at=now, position_in_playlist=2))
    api_db.commit()
    _seed_recording(api_db, event, "t-full", range(100), 10000)  # coverage 1.0
    _seed_recording(api_db, event, "t-gap", range(99), 10000)  # coverage 0.99
    r = client.get("/api/public/waveforms?ids=t-full,t-gap,t-unknown")
    assert r.status_code == 200
    body = r.json()
    assert body["complete"] == {"t-full": True, "t-gap": False, "t-unknown": False}  # D-536: daemon mode (default)


def test_d623_public_waveforms_invalidated_map(client, api_db, seeded):
    """D-623: the waveforms endpoint carries an invalidated map (status == "invalidated");
    an invalidated row at 100% coverage is still complete=true, so the frontend "!" branch
    (done && invalidated) can trigger."""
    from app.models import Song

    event = seeded["event"]
    now = to_iso(datetime.now(timezone.utc))
    api_db.add(Song(event_id=event.id, spotify_track_id="t-inv", title="Inv", artist="A", duration_ms=10000,
                    added_by_user_id=None, added_at=now, position_in_playlist=1))
    api_db.add(Song(event_id=event.id, spotify_track_id="t-ok", title="Ok", artist="B", duration_ms=10000,
                    added_by_user_id=None, added_at=now, position_in_playlist=2))
    api_db.commit()
    _seed_recording(api_db, event, "t-inv", range(100), 10000, status="invalidated")  # full coverage, invalidated
    _seed_recording(api_db, event, "t-ok", range(100), 10000)  # complete
    r = client.get("/api/public/waveforms?ids=t-inv,t-ok,t-unknown")
    assert r.status_code == 200
    body = r.json()
    assert body["invalidated"] == {"t-inv": True, "t-ok": False, "t-unknown": False}
    # VERIFY: done must be true for invalidated + 100% so the "!" branch triggers
    assert body["complete"]["t-inv"] is True


def test_d536_admin_playlist_waveform_complete(client, api_db, seeded, monkeypatch):
    from app.models import Song

    event = seeded["event"]
    now = to_iso(datetime.now(timezone.utc))
    s1 = Song(event_id=event.id, spotify_track_id="t-full", title="Voll", artist="A", duration_ms=10000,
              added_by_user_id=None, added_at=now, position_in_playlist=1)
    s2 = Song(event_id=event.id, spotify_track_id="t-gap", title="Lücke", artist="B", duration_ms=10000,
              added_by_user_id=None, added_at=now, position_in_playlist=2)
    api_db.add_all([s1, s2])
    api_db.commit()
    _seed_recording(api_db, event, "t-full", range(100), 10000)
    _seed_recording(api_db, event, "t-gap", range(50), 10000, status="partial")
    _login(client, "admin", "admin-password-123")
    r = client.get("/api/admin/playlist")
    assert r.status_code == 200
    flags = {s["spotify_track_id"]: s["waveform_complete"] for s in r.json()["songs"]}
    assert flags == {"t-full": True, "t-gap": False}  # D-536: daemon mode
    # api mode: no marker (null per song, empty complete map on the waveforms endpoint)
    from types import SimpleNamespace

    monkeypatch.setattr("app.routes.admin_playlist.get_settings", lambda: SimpleNamespace(waveform_source="api"))
    monkeypatch.setattr("app.routes.public.get_settings", lambda: SimpleNamespace(waveform_source="api"))
    r = client.get("/api/admin/playlist")
    assert all(s["waveform_complete"] is None for s in r.json()["songs"])
    r = client.get("/api/public/waveforms?ids=t-full")
    assert r.json()["complete"] == {}


# --- D-584: waveform JSON export endpoint (values + history + flags + metrics) ---


def test_d584_waveform_export_endpoint(client, api_db, seeded, monkeypatch):
    from app.models import TrackWaveformRecording

    event = seeded["event"]
    _seed_recording(api_db, event, "t-exp", range(100), 10000, status="partial", plays=2, pending=1)
    row = api_db.execute(select(TrackWaveformRecording).where(
        TrackWaveformRecording.event_id == event.id, TrackWaveformRecording.spotify_track_id == "t-exp"
    )).scalar_one()
    row.analysis_history = _json.dumps({"blocks": {"0": [[0.5, 0.5], [0.6, 0.6]]}, "bpm": [120.0, 121.0], "flags": {"5": [["zaag"]]}})
    row.feature_flags = _json.dumps({"5": ["zaag"]})
    row.energy_score = 77
    row.bpm = 120.5
    row.track_key = 3
    row.track_mode = 1
    api_db.commit()
    r = client.get("/api/public/waveforms/t-exp/export")
    assert r.status_code == 200
    body = r.json()
    assert body["spotify_track_id"] == "t-exp"
    assert body["event_id"] == event.id
    assert body["status"] == "partial" and body["block_ms"] == 100 and body["duration_ms"] == 10000
    assert body["values"] == {str(i): [0.5, 0.5] for i in range(100)}  # raw blocks incl. gaps
    assert body["analysis_history"]["blocks"]["0"] == [[0.5, 0.5], [0.6, 0.6]]  # measurement history
    assert body["analysis_history"]["flags"] == {"5": [["zaag"]]}
    assert body["feature_flags"] == {"5": ["zaag"]}
    assert body["energy_score"] == 77 and body["bpm"] == 120.5
    assert body["track_key"] == 3 and body["track_mode"] == 1
    assert body["recording_plays"] == 2 and body["revalidation_pending"] == 1
    assert body["exported_at"]
    # unknown track -> 404 with German message
    r = client.get("/api/public/waveforms/t-unknown/export")
    assert r.status_code == 404
    assert r.json()["error"]["message"] == "Keine Aufnahme vorhanden"
    # outside daemon mode -> 404 as well
    from types import SimpleNamespace

    monkeypatch.setattr("app.routes.public.get_settings", lambda: SimpleNamespace(waveform_source="api"))
    assert client.get("/api/public/waveforms/t-exp/export").status_code == 404


# --- D-544: waveform_record_mode of the current song (status + SSE snapshot) ---


def _seed_playing_current(api_db, seeded, track_id="t-rec", title="Testlied"):
    """D-544: a matched Song plus a device report with a playing playback -> current song."""
    from app.models import PlaybackDevice, Song

    now = to_iso(datetime.now(timezone.utc))
    api_db.add(Song(event_id=seeded["event"].id, spotify_track_id=track_id, title=title, artist="Künstler",
                    duration_ms=10000, added_by_user_id=None, added_at=now, position_in_playlist=1))
    api_db.add(PlaybackDevice(
        name="pc", device_token_hash=hash_token("tok"), last_seen=now, spotify_process_status="running",
        last_report_json=_json.dumps({"playback": {"playing": True, "title": title, "artist": "Künstler", "position_ms": 3000},
                                       "audio_devices": [], "loopback_available": True}),
        restart_on_exit=1, listener_address="192.168.1.5:9753", created_at=now,
    ))
    api_db.commit()


def test_d544_status_record_mode_tree(client, api_db, seeded, monkeypatch):
    from types import SimpleNamespace

    from app.routes import device as device_routes
    from app.routes import public as public_routes

    device_routes._wf_sessions.clear()
    event = seeded["event"]
    _seed_playing_current(api_db, seeded)
    try:
        # no recording row -> initial
        r = client.get("/api/public/status")
        assert r.json()["current"]["spotify_track_id"] == "t-rec"
        assert r.json()["current"]["waveform_record_mode"] == "initial"
        # growing, plays 0 -> initial
        _seed_recording(api_db, event, "t-rec", range(30), 10000, status="growing", plays=0)
        assert client.get("/api/public/status").json()["current"]["waveform_record_mode"] == "initial"
        # partial, plays 1 -> full_revalidation
        _seed_recording(api_db, event, "t-rec", range(50), 10000, status="partial", plays=1)
        assert client.get("/api/public/status").json()["current"]["waveform_record_mode"] == "full_revalidation"
        # partial, plays 2 -> partial_refetch
        _seed_recording(api_db, event, "t-rec", range(50), 10000, status="partial", plays=2)
        assert client.get("/api/public/status").json()["current"]["waveform_record_mode"] == "partial_refetch"
        # revalidation_pending -> full_revalidation (first hit wins)
        _seed_recording(api_db, event, "t-rec", range(50), 10000, status="partial", plays=2, pending=1)
        assert client.get("/api/public/status").json()["current"]["waveform_record_mode"] == "full_revalidation"
        # complete (coverage 1.0) -> None (never re-recorded)
        _seed_recording(api_db, event, "t-rec", range(100), 10000, status="complete", plays=3, pending=0)
        assert client.get("/api/public/status").json()["current"]["waveform_record_mode"] is None
        # an ACTIVE session wins over the row (D-531 restart-safe session mode)
        device_routes._wf_sessions[(event.id, "t-rec")] = {"mode": "partial_refetch", "frontier": 0}
        assert client.get("/api/public/status").json()["current"]["waveform_record_mode"] == "partial_refetch"
        device_routes._wf_sessions.clear()
        # SSE snapshot carries the same field
        snap = public_routes._live_snapshot(db=api_db)
        assert snap["waveform_record_mode"] is None  # complete row
        _seed_recording(api_db, event, "t-rec", range(50), 10000, status="partial", plays=2)
        snap = public_routes._live_snapshot(db=api_db)
        assert snap["waveform_record_mode"] == "partial_refetch"
        # api mode: the field exists but is null
        monkeypatch.setattr("app.routes.public.get_settings", lambda: SimpleNamespace(waveform_source="api"))
        r = client.get("/api/public/status")
        assert r.json()["current"]["waveform_record_mode"] is None
        snap = public_routes._live_snapshot(db=api_db)
        assert snap["waveform_record_mode"] is None
    finally:
        device_routes._wf_sessions.clear()


# --- B6: empty latest_add_time must not 500 the validation chain ---


def test_b6_parse_iso_or_none_treats_blank_as_unset():
    from app.timeutil import parse_iso, parse_iso_or_none

    assert parse_iso_or_none(None) is None
    assert parse_iso_or_none("") is None
    assert parse_iso_or_none("   ") is None
    assert parse_iso_or_none("2025-01-01T12:00:00+00:00") is not None
    with pytest.raises(ValueError):
        parse_iso("")  # strict parser still rejects blank input


def test_b6_latest_add_time_blank_string_is_unset(db, event, user):
    from app.services.validation_chain import ChainContext, _check_latest_add_time
    from app.models import EventConfig

    config = db.get(EventConfig, event.id)
    for blank in (None, "", "   "):
        event.latest_add_time = blank
        ctx = ChainContext(event=event, config=config, state=None, track_duration_ms=1000, duplicate=False)
        _check_latest_add_time(ctx)  # must not raise


def test_b6_api_user_add_with_empty_latest_add_time(client, api_db, seeded, monkeypatch):
    """B6 regression: POST /api/me/songs with latest_add_time='' -> 201 (not 500),
    budget reduced by the track duration, song_add audit entry written."""
    from app.models import AuditLog, Song, UserEventState
    from sqlalchemy import select
    import app.routes.user as up
    import app.services.playback as playback

    event = seeded["event"]
    event.latest_add_time = ""  # the reported bug: empty string instead of None
    api_db.commit()

    class FakeSpotify:
        async def get_track(self, track_id, token):
            return {"name": "B6 Song", "artists": [{"name": "Künstler"}], "duration_ms": 180000, "album": {"images": []}}

        async def add_items(self, *a, **k):
            return {"snapshot_id": "snap-b6"}

    async def fake_token(db, account, client=None):
        return "tok"

    monkeypatch.setattr(up, "SpotifyClient", lambda: FakeSpotify())
    monkeypatch.setattr(playback, "get_valid_token", fake_token)  # user.py imports it lazily

    _login(client, "bob", "bob-password-123")
    r = client.post("/api/me/songs", json={"spotify_track_id": "c" * 22})
    assert r.status_code == 201, r.text

    state = api_db.execute(
        select(UserEventState).where(UserEventState.event_id == event.id, UserEventState.user_id == seeded["user"].id)
    ).scalar_one()
    assert state.budget_remaining_sec == 10 * 60 - 180  # day-1 budget minus 180 s track
    entry = api_db.execute(select(AuditLog).where(AuditLog.action == "song_add").order_by(AuditLog.id.desc())).scalars().first()
    assert entry is not None
    assert api_db.execute(select(Song.id).where(Song.spotify_track_id == "c" * 22)).first() is not None


# --- B11: connection pool sizing + SSE stream without a held DB session ---


def test_b11_engine_pool_explicitly_sized():
    """B11: the file-backed engine uses an explicitly sized pool (B11 pool exhaustion
    was QueuePool size 5 + overflow 10 while the SSE stream held a session)."""
    from app.db import get_engine

    pool = get_engine().pool
    assert pool.size() == 10
    assert pool._max_overflow == 20


def test_b11_status_stream_first_event_is_snapshot(client, seeded):
    """B11: the SSE stream answers with a snapshot as first event and runs without a
    request-scoped DB session (snapshot taken in a short-lived session)."""
    with client.stream("GET", "/api/public/status/stream") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        event_name = None
        data = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                event_name = line[len("event: "):]
            elif line.startswith("data: "):
                data = _json.loads(line[len("data: "):])
                break
    assert event_name == "snapshot"
    assert data is not None and "position_ms" in data and "waveform_live" in data


# --- B4: removed songs in queue/admin views + re-add endpoint ---


def test_b4_api_queue_lists_removed_at_end_and_admin_flags(client, api_db, seeded, monkeypatch):
    """B4: public queue carries removed songs at the end (removed=true, position=null),
    admin playlist carries removed/removed_at; total duration counts active only."""
    from app.models import Song
    from app.timeutil import utcnow_iso

    now = datetime.now(timezone.utc)
    active = Song(event_id=seeded["event"].id, spotify_track_id="a" * 22, title="Aktiv", artist="X",
                 duration_ms=60000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=1)
    removed = Song(event_id=seeded["event"].id, spotify_track_id="r" * 22, title="Alt", artist="Y",
                  duration_ms=30000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=2,
                  removed_at=utcnow_iso())
    api_db.add_all([active, removed])
    api_db.commit()

    r = client.get("/api/public/status")
    assert r.status_code == 200, r.text
    queue = r.json()["queue"]
    assert [q["spotify_track_id"] for q in queue] == ["a" * 22, "r" * 22]
    assert queue[0]["removed"] is False and queue[0]["position"] == 1
    assert queue[1]["removed"] is True and queue[1]["position"] is None and queue[1]["removed_at"]
    assert r.json()["total_duration_ms"] == 60000  # removed not counted

    _login(client, "admin", "admin-password-123")
    r = client.get("/api/admin/playlist")
    assert r.status_code == 200, r.text
    rows = {s["spotify_track_id"]: s for s in r.json()["songs"]}
    assert rows["a" * 22]["removed"] is False
    assert rows["r" * 22]["removed"] is True and rows["r" * 22]["removed_at"]


def test_b4_api_readd_endpoint(client, api_db, seeded, monkeypatch):
    """B4: POST /api/admin/playlist/songs/{id}/re-add reactivates a removed song with
    the chosen user (budget charged) - 404 without removed mark is rejected as 409."""
    from app.models import Song, UserEventState
    from app.timeutil import utcnow_iso
    from sqlalchemy import select
    import app.routes.admin_playlist as ap
    import app.services.playback as playback

    now = datetime.now(timezone.utc)
    removed = Song(event_id=seeded["event"].id, spotify_track_id="r" * 22, title="Alt", artist="Y",
                   duration_ms=120000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=3,
                   removed_at=utcnow_iso())
    api_db.add(removed)
    api_db.commit()

    class FakeSpotify:
        async def add_items(self, *a, **k):
            return {"snapshot_id": "snap-readd"}

    async def fake_token(db, account, client=None):
        return "tok"

    monkeypatch.setattr(ap, "SpotifyClient", lambda: FakeSpotify())
    monkeypatch.setattr(ap, "get_valid_token", fake_token)
    monkeypatch.setattr(playback, "get_valid_token", fake_token)

    _login(client, "admin", "admin-password-123")
    # not removed -> 409
    r = client.post("/api/admin/playlist/songs/999999/re-add", json={"user_id": seeded["user"].id})
    assert r.status_code == 404
    r = client.post(f"/api/admin/playlist/songs/{removed.id}/re-add", json={"user_id": None})
    assert r.status_code == 201, r.text
    api_db.expire_all()
    row = api_db.get(Song, removed.id)
    assert row.removed_at is None and row.position_in_playlist == 1

    # re-add with a user charges the day-1 budget (10 min - 120 s)
    removed.removed_at = utcnow_iso()
    api_db.commit()
    r = client.post(f"/api/admin/playlist/songs/{removed.id}/re-add", json={"user_id": seeded["user"].id})
    assert r.status_code == 201, r.text
    state = api_db.execute(
        select(UserEventState).where(UserEventState.event_id == seeded["event"].id, UserEventState.user_id == seeded["user"].id)
    ).scalar_one()
    assert state.budget_remaining_sec == 10 * 60 - 120
    api_db.expire_all()
    assert api_db.get(Song, removed.id).removed_at is None


def test_b4_api_clear_play_stats_deletes_removed_rows(client, api_db, seeded):
    """B4: play-stats clear also permanently deletes removed song rows."""
    from app.models import Song
    from app.timeutil import utcnow_iso
    from sqlalchemy import select

    now = datetime.now(timezone.utc)
    removed = Song(event_id=seeded["event"].id, spotify_track_id="r" * 22, title="Alt", artist="Y",
                   duration_ms=1000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=2,
                   removed_at=utcnow_iso())
    api_db.add(removed)
    api_db.commit()
    _login(client, "admin", "admin-password-123")
    r = client.post("/api/admin/playlist/play-stats/clear")
    assert r.status_code == 200, r.text
    assert r.json()["removed_songs_deleted"] == 1
    api_db.expire_all()
    assert api_db.execute(select(Song.id).where(Song.id == removed.id)).first() is None


# --- B5: /api/public/status volume_percent follows the configured volume channel ---


def test_b5_api_status_volume_percent_follows_channel(client, api_db, seeded, monkeypatch):
    """B5: with channel daemon_os the status carries the daemon's get_device_volume
    value (5 s cache); webapi channel carries the watchdog value; fallback 50."""
    from app.models import AppSetting, PlaybackDevice
    from app.services import volume
    from app.services.playback import hash_token

    volume._reset_volume_read_cache()
    api_db.add(AppSetting(key="volume_channel", value="daemon_os"))
    api_db.add(PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(datetime.now(timezone.utc)),
                              spotify_process_status="running", last_report_json=None, restart_on_exit=1,
                              listener_address="127.0.0.1:9753", created_at=to_iso(datetime.now(timezone.utc))))
    api_db.commit()
    calls = []

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        calls.append(action)
        return {"ok": True, "state": {"percent": 37}}

    monkeypatch.setattr(volume, "daemon_action", fake_daemon_action)
    r = client.get("/api/public/status")
    assert r.status_code == 200, r.text
    assert r.json()["volume_percent"] == 37
    assert calls == ["get_device_volume"]
    # within the 5 s cache: no second daemon call
    r = client.get("/api/public/status")
    assert r.json()["volume_percent"] == 37
    assert calls == ["get_device_volume"]
    volume._reset_volume_read_cache()

    # webapi channel -> watchdog value, fallback 50 without one
    api_db.execute(AppSetting.__table__.delete().where(AppSetting.key == "volume_channel"))
    api_db.commit()
    r = client.get("/api/public/status")
    assert r.status_code == 200
    assert r.json()["volume_percent"] == 50
