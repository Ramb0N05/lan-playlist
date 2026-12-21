"""Monitoring status + device-token persistence tests (Spotify mocked/absent)."""

import json
import os

# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")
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
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-monitoring.db"

import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-monitoring.db{_suffix}")
    if _p.exists():
        _p.unlink()

from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import AppSetting, Event, PlaybackDevice, User  # noqa: E402
from app.services import playback as playback_svc  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_daemon_http_client():
    # D-516: the persistent daemon client is a module global - reset it around every
    # test so monkeypatched httpx.AsyncClient classes always take effect
    import app.services.playback as pb

    pb._daemon_http_client = None
    pb._daemon_http_client_loop = None
    yield
    pb._daemon_http_client = None
    pb._daemon_http_client_loop = None


@pytest.fixture()
def mdb():
    for suffix in ("", "-wal", "-shm"):
        p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-monitoring-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-monitoring-fixture.db", connect_args={"check_same_thread": False})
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
        status="active", active_playlist_id="pl1", timezone="UTC", created_at=to_iso(now),
        location_lat=52.5, location_lng=13.4,
    ))
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def client(mdb):
    app = create_app()

    def override_get_db():
        yield mdb

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _login_admin(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200


def test_monitoring_status_no_longer_500_and_has_current_track(client, mdb):
    # watchdog reports a current track that is neither in Song nor in TrackCache
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "abc123", "progress_ms": 5000, "warnings": []})))
    mdb.commit()
    _login_admin(client)
    r = client.get("/api/admin/playback/status")
    assert r.status_code == 200
    body = r.json()
    assert body["current_track"]["id"] == "abc123"
    assert "title" in body["current_track"] and "artist" in body["current_track"]
    assert "server_time" in body


def test_public_status_matches_monitoring_current_track(client, mdb):
    from app.models import Song

    now = to_iso(datetime.now(timezone.utc))
    mdb.add(Song(event_id=1, spotify_track_id="abc123", title="Titel", artist="Künstler", duration_ms=1000, added_by_user_id=None, added_at=now, position_in_playlist=1))
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "abc123", "progress_ms": 42, "warnings": []})))
    mdb.commit()
    pub = client.get("/api/public/status").json()
    _login_admin(client)
    mon = client.get("/api/admin/playback/status").json()
    assert pub["current"]["title"] == "Titel" == mon["current_track"]["title"]
    assert pub["current"]["artist"] == "Künstler" == mon["current_track"]["artist"]
    assert pub["current"]["spotify_track_id"] == mon["current_track"]["id"] == "abc123"


def test_device_token_survives_runtime_clear(mdb):
    device = PlaybackDevice(name="PC", device_token_hash=playback_svc.hash_token("plain-token-123"), created_at=to_iso(datetime.now(timezone.utc)))
    mdb.add(device)
    mdb.commit()
    playback_svc.store_device_token(mdb, device.id, "plain-token-123")
    mdb.commit()
    # simulate container restart: runtime dict is empty, DB (volume) persists
    playback_svc._runtime_tokens.clear()
    assert playback_svc.get_runtime_token(mdb, device.id) == "plain-token-123"
    # wrong/missing rows yield nothing
    assert playback_svc.get_runtime_token(mdb, 999) is None
    # stored value is not plaintext
    row = mdb.get(AppSetting, f"device_token_enc_{device.id}")
    assert "plain-token-123" not in row.value


# --- MOD-010: monitoring current track comes from the daemon-merge, not the watchdog alone ---


def _seed_song(mdb, track_id="t1", title="Testlied", artist="K\u00fcnstler"):
    from app.models import Song

    mdb.add(Song(event_id=1, spotify_track_id=track_id, title=title, artist=artist, duration_ms=200000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=1))
    mdb.commit()


def _seed_device(mdb, playback: dict, age_sec: float):
    from app.models import PlaybackDevice

    now = datetime.now(timezone.utc)
    dev = PlaybackDevice(
        name="pc", device_token_hash=playback_svc.hash_token("tok"),
        last_seen=to_iso(now - timedelta(seconds=age_sec)),
        spotify_process_status="running",
        last_report_json=json.dumps({"playback": playback}, ensure_ascii=False),
        restart_on_exit=1, listener_address="192.168.1.5:9753", created_at=to_iso(now),
    )
    mdb.add(dev)
    mdb.commit()
    return dev


def test_monitoring_current_track_source_daemon_on_fresh_report(client, mdb):
    _seed_song(mdb)
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "other", "progress_ms": 5, "warnings": []})))
    mdb.commit()
    _seed_device(mdb, {"playing": True, "title": "Testlied", "artist": "K\u00fcnstler", "position_ms": 42000}, age_sec=1)
    _login_admin(client)
    body = client.get("/api/admin/playback/status").json()
    ct = body["current_track"]
    assert ct["source"] == "daemon"  # MOD-010
    assert ct["title"] == "Testlied" and ct["artist"] == "K\u00fcnstler" and ct["id"] == "t1"
    assert ct["observed_at"] is not None and ct["position_ms"] == 42000 and ct["is_playing"] is True


def test_monitoring_current_track_source_web_api_on_stale_report(client, mdb):
    _seed_song(mdb, track_id="t9", title="Anderer", artist="Andere")
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "t9", "progress_ms": 777, "playing": True, "warnings": []})))
    mdb.commit()
    _seed_device(mdb, {"playing": True, "title": "Testlied", "artist": "K\u00fcnstler", "position_ms": 42000}, age_sec=600)
    _login_admin(client)
    body = client.get("/api/admin/playback/status").json()
    ct = body["current_track"]
    assert ct["source"] == "web_api"  # MOD-010
    assert ct["id"] == "t9" and ct["title"] == "Anderer" and ct["position_ms"] == 777


# --- MOD-200: both endpoints derive title/artist/is_playing/source from exactly one merge; no track id in display fields ---


def test_mod200_daemon_only_without_playback_account_both_endpoints_identical(client, mdb):
    # fresh daemon report, no watchdog_last row and no SpotifyAccount rows at all
    _seed_song(mdb)
    _seed_device(mdb, {"playing": True, "title": "Testlied", "artist": "K\\u00fcnstler", "position_ms": 42000}, age_sec=1)
    pub = client.get("/api/public/status").json()
    _login_admin(client)
    mon = client.get("/api/admin/playback/status").json()
    assert pub["current"]["title"] == mon["current_track"]["title"] == "Testlied"
    assert pub["current"]["artist"] == mon["current_track"]["artist"] == "K\\u00fcnstler"
    assert pub["current"]["is_playing"] is True and mon["current_track"]["is_playing"] is True
    assert pub["current"]["source"] == mon["current_track"]["source"] == "daemon"


def test_mod200_no_title_means_no_track_id_in_display_fields(client, mdb):
    import re

    # watchdog knows only a raw 22-char track id that resolves to nothing; no daemon report
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "4uLU6hMCjMI75M1A2tKUQC", "progress_ms": 5, "warnings": [], "playing": True})))
    mdb.commit()
    _login_admin(client)
    mon = client.get("/api/admin/playback/status").json()
    ct = mon["current_track"]
    assert ct["title"] is None and ct["artist"] is None
    assert ct["is_playing"] is True and ct["source"] == "web_api"  # merged state, not watchdog.playing alone
    for field in ("title", "artist"):
        assert not re.fullmatch(r"[A-Za-z0-9]{22}", ct[field] or "")


# --- MOD-310: daemon route forwards device_volume; spotify_volume is gone (422) ---


def test_daemon_route_forwards_device_volume(client, mdb, monkeypatch):
    device = PlaybackDevice(
        name="pc", device_token_hash=playback_svc.hash_token("tok"),
        last_seen=to_iso(datetime.now(timezone.utc)), listener_address="10.0.0.9:9753",
        spotify_process_status="running", restart_on_exit=1, created_at=to_iso(datetime.now(timezone.utc)),
    )
    mdb.add(device)
    mdb.commit()
    playback_svc.remember_device_token(device.id, "tok")

    captured = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"ok": True, "state": {"action": "device_volume"}}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            return FakeResponse()

    import app.services.playback as pb

    monkeypatch.setattr(pb.httpx, "AsyncClient", FakeClient)
    pb._daemon_http_client = None  # D-516: force construction through the patched class
    try:
        _login_admin(client)
        r = client.post(f"/api/admin/playback/daemon/{device.id}/device_volume", json={"args": {"percent": 65}})
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert captured["url"] == "http://10.0.0.9:9753/command"
        assert captured["json"] == {"command": "device_volume", "args": {"percent": 65}}  # MOD-310
    finally:
        pb._daemon_http_client = None


def test_daemon_route_rejects_spotify_volume(client, mdb):
    _login_admin(client)
    r = client.post("/api/admin/playback/daemon/1/spotify_volume", json={"args": {"percent": 65}})
    assert r.status_code == 422  # MOD-310: spotify_volume removed from the whitelist


def test_daemon_route_rejects_unknown_action(client, mdb):
    _login_admin(client)
    r = client.post("/api/admin/playback/daemon/1/not_a_command", json={})
    assert r.status_code == 422


# --- MOD-351: open_playlist resolves the active event's playlist server-side ---


def _device_with_token(mdb):
    device = PlaybackDevice(
        name="pc", device_token_hash=playback_svc.hash_token("tok"),
        last_seen=to_iso(datetime.now(timezone.utc)), listener_address="10.0.0.9:9753",
        spotify_process_status="running", restart_on_exit=1, created_at=to_iso(datetime.now(timezone.utc)),
    )
    mdb.add(device)
    mdb.commit()
    playback_svc.remember_device_token(device.id, "tok")
    return device


class _FakeDaemonResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _patch_daemon_http(monkeypatch, captured, payload):
    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            return _FakeDaemonResponse(payload)

    import app.services.playback as pb

    monkeypatch.setattr(pb.httpx, "AsyncClient", FakeClient)


def test_open_playlist_sends_active_event_playlist_uri(client, mdb, monkeypatch):
    device = _device_with_token(mdb)
    captured = {}
    _patch_daemon_http(monkeypatch, captured, {"ok": True, "state": {}})
    _login_admin(client)
    r = client.post(f"/api/admin/playback/daemon/{device.id}/open_playlist", json={})
    assert r.status_code == 200 and r.json()["ok"] is True
    # MOD-351: the real event playlist URI, not a frontend placeholder
    assert captured["json"] == {"command": "open_playlist", "args": {"playlist_uri": "spotify:playlist:pl1"}}


def test_open_playlist_without_active_event_returns_no_event(client, mdb, monkeypatch):
    from app.models import Event

    device = _device_with_token(mdb)
    event = mdb.execute(select(Event)).scalars().first()
    event.status = "finished"
    mdb.commit()
    captured = {}
    _patch_daemon_http(monkeypatch, captured, {"ok": True, "state": {}})
    _login_admin(client)
    r = client.post(f"/api/admin/playback/daemon/{device.id}/open_playlist", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and body["error"]["code"] == "no_event"
    assert "aktives Event" in body["error"]["message"]
    assert "json" not in captured  # nothing forwarded to the daemon


def test_daemon_route_whitelists_read_only_volume_commands(client, mdb, monkeypatch):
    device = _device_with_token(mdb)
    captured = {}
    _patch_daemon_http(monkeypatch, captured, {"ok": True, "state": {"percent": 33}})
    _login_admin(client)
    for action in ("get_volume", "get_device_volume"):
        r = client.post(f"/api/admin/playback/daemon/{device.id}/{action}", json={})
        assert r.status_code == 200, action
        assert captured["json"] == {"command": action, "args": {}}
        assert r.json()["state"]["percent"] == 33


# --- MOD-352: list_devices/set_device responses update last_report_json ---


def test_set_device_response_updates_stored_devices_and_default(client, mdb, monkeypatch):
    device = _device_with_token(mdb)
    payload = {"ok": True, "state": {"devices": [
        {"id": "d1", "name": "Alt", "is_default": False},
        {"id": "d2", "name": "Neu", "is_default": True},
    ]}}
    _patch_daemon_http(monkeypatch, {}, payload)
    _login_admin(client)
    r = client.post(f"/api/admin/playback/daemon/{device.id}/set_device", json={"args": {"device_id": "d2"}})
    assert r.json()["ok"] is True
    report = json.loads(mdb.get(PlaybackDevice, device.id).last_report_json)
    assert report["audio_devices"][1]["id"] == "d2"
    assert report["default_device"] == "d2"  # "(Standard)" marker + reload preselect
    mon = client.get("/api/admin/playback/status").json()
    assert mon["devices"][0]["default_device"] == "d2"
    assert mon["devices"][0]["audio_devices"][1]["is_default"] is True


# --- MOD-353: duration fallback chain on the public status ---


def test_public_status_duration_from_daemon_report_without_song_match(client, mdb):
    # daemon reports a song that is not in the event queue; duration comes from mpris:length
    _seed_device(mdb, {"playing": True, "title": "Externer Song", "artist": "Jemand", "position_ms": 5, "duration_ms": 123456}, age_sec=1)
    pub = client.get("/api/public/status").json()
    assert pub["current"]["title"] == "Externer Song"
    assert pub["current"]["duration_ms"] == 123456  # not 0


def test_resolve_current_track_fetches_api_exactly_once_on_cache_miss(mdb, monkeypatch):
    import asyncio

    from app.models import TrackCache
    from app.services import playback as pb

    calls = {"n": 0}

    class FakeSpotifyClient:
        async def get_track(self, track_id, token):
            calls["n"] += 1
            return {"id": track_id, "name": "Neu", "artists": [{"name": "Band"}], "duration_ms": 999000, "album": {"images": []}}

    async def fake_token(db, account, client=None):
        return "tok"

    monkeypatch.setattr(pb, "get_valid_token", fake_token)
    monkeypatch.setattr("app.spotify.client.SpotifyClient", FakeSpotifyClient)
    first = asyncio.run(pb.resolve_current_track(mdb, "zz9"))
    second = asyncio.run(pb.resolve_current_track(mdb, "zz9"))
    assert calls["n"] == 1  # exactly one API call, then the cache serves it
    assert first["duration_ms"] == second["duration_ms"] == 999000
    assert mdb.get(TrackCache, "zz9") is not None


# --- B4: lazy backfill of TrackCache.cover_url_300 (Spotify get_track mocked) ---


def test_backfill_cover_300_fills_null_rows_exactly_once(mdb, monkeypatch):
    import asyncio

    from app.models import TrackCache
    from app.services import playback as pb

    mdb.add(TrackCache(spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=1000,
                      cover_url="http://img/t1-64", cover_url_300=None, fetched_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()
    calls = {"n": 0}

    class FakeSpotifyClient:
        async def get_track(self, track_id, token):
            calls["n"] += 1
            return {"id": track_id, "name": "Testlied", "artists": [{"name": "K\u00fcnstler"}], "duration_ms": 1000,
                    "album": {"images": [{"url": "http://img/t1-640", "width": 640}, {"url": "http://img/t1-300", "width": 300}, {"url": "http://img/t1-64", "width": 64}]}}

    async def fake_token(db, account, client=None):
        return "tok"

    monkeypatch.setattr(pb, "get_valid_token", fake_token)
    monkeypatch.setattr("app.spotify.client.SpotifyClient", FakeSpotifyClient)
    asyncio.run(pb.backfill_cover_300(mdb, ["t1"]))
    assert calls["n"] == 1  # exactly one get_track per affected track
    assert mdb.get(TrackCache, "t1").cover_url_300 == "http://img/t1-300"  # closest to 300x300
    asyncio.run(pb.backfill_cover_300(mdb, ["t1"]))  # row is filled now -> no second call
    assert calls["n"] == 1


def test_backfill_cover_300_without_token_or_rows_is_a_noop(mdb, monkeypatch):
    import asyncio

    from app.models import TrackCache
    from app.services import playback as pb

    calls = {"n": 0}

    class ExplodingClient:
        async def get_track(self, track_id, token):
            calls["n"] += 1
            raise AssertionError("must not be called")

    monkeypatch.setattr("app.spotify.client.SpotifyClient", ExplodingClient)
    # no token (no SpotifyAccount rows in mdb) -> no API call even with a NULL row
    mdb.add(TrackCache(spotify_track_id="t2", title="X", artist="Y", duration_ms=1,
                      cover_url="http://img/t2-64", cover_url_300=None, fetched_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()
    asyncio.run(pb.backfill_cover_300(mdb, ["t2"]))
    assert calls["n"] == 0
    assert mdb.get(TrackCache, "t2").cover_url_300 is None
    asyncio.run(pb.backfill_cover_300(mdb, []))  # empty input: no-op, never raises


def test_public_status_backfills_cover_300_and_serves_300_variant(client, mdb, monkeypatch):
    import asyncio

    from app.models import Song, TrackCache
    from app.services import playback as pb

    now = to_iso(datetime.now(timezone.utc))
    mdb.add(Song(event_id=1, spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000, added_by_user_id=None, added_at=now, position_in_playlist=1))
    mdb.add(TrackCache(spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000,
                      cover_url="http://img/t1-64", cover_url_300=None, fetched_at=now))
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "t1", "progress_ms": 5, "warnings": []})))
    mdb.commit()
    calls = {"n": 0}

    class FakeSpotifyClient:
        async def get_track(self, track_id, token):
            calls["n"] += 1
            return {"id": track_id, "name": "Testlied", "artists": [{"name": "K\u00fcnstler"}], "duration_ms": 200000,
                    "album": {"images": [{"url": "http://img/t1-300", "width": 300}, {"url": "http://img/t1-64", "width": 64}]}}

    async def fake_token(db, account, client=None):
        return "tok"

    monkeypatch.setattr(pb, "get_valid_token", fake_token)
    monkeypatch.setattr("app.spotify.client.SpotifyClient", FakeSpotifyClient)
    pub = client.get("/api/public/status").json()
    # D-513: the status read lazily backfills cover_url_300 AND cover_urls - two
    # get_track calls for the row that is NULL in both (no >300 image -> large = largest)
    assert calls["n"] == 2
    assert pub["current"]["cover_url_300"] == "http://img/t1-300"
    assert pub["current"]["cover_url_large"] == "http://img/t1-300"  # fallback: largest available
    pub2 = client.get("/api/public/status").json()
    assert calls["n"] == 2  # second read served from the cache, no repeated API call
    assert pub2["current"]["cover_url_300"] == "http://img/t1-300"
    assert pub2["current"]["cover_url_large"] == "http://img/t1-300"


# --- MOD-354/MOD-355: monitoring current_track duration_ms + in_queue ---


def test_monitoring_current_track_duration_and_in_queue_matched(client, mdb):
    _seed_song(mdb)
    _seed_device(mdb, {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 1000, "duration_ms": 200000}, age_sec=1)
    _login_admin(client)
    ct = client.get("/api/admin/playback/status").json()["current_track"]
    assert ct["duration_ms"] == 200000  # MOD-354
    assert ct["in_queue"] is True  # MOD-355


def test_monitoring_manual_queue_detected_when_not_in_event_songs(client, mdb):
    _seed_song(mdb)
    _seed_device(mdb, {"playing": True, "title": "Manuell", "artist": "Jemand", "position_ms": 1000, "duration_ms": 5555}, age_sec=1)
    _login_admin(client)
    ct = client.get("/api/admin/playback/status").json()["current_track"]
    assert ct["in_queue"] is False  # MOD-355: manually queued song
    assert ct["duration_ms"] == 5555  # from the daemon report (no song match)


def test_d479_unknown_track_cover_persists_on_public_and_monitoring(client, mdb):
    # D-479: an unknown track (manual queue) keeps its large cover on Public Home
    # (current-cover-large) and on the monitoring page for the whole song - also beyond
    # the 5 s watchdog freshness window and across reloads (repeated reads), without a
    # queue highlight
    from app.models import TrackCache

    now = datetime.now(timezone.utc)
    stale = to_iso(now - timedelta(hours=1))  # watchdog snapshot older than any freshness window
    _seed_song(mdb)
    mdb.add(TrackCache(spotify_track_id="ux", title="Manueller Song", artist="Fremd", duration_ms=123000,
                       cover_url="http://img/u64", cover_url_300="http://img/u300", fetched_at=stale))
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({
        "ts": stale, "warnings": [], "playing": True, "current_track": "ux",
        "current_title": "Manueller Song", "current_artist": "Fremd", "progress_ms": 1000,
        "current_cover_url": "http://img/wd64", "current_cover_url_300": "http://img/wd300",
    })))
    mdb.commit()
    _seed_device(mdb, {"playing": True, "title": "Manueller Song", "artist": "Fremd", "position_ms": 5000, "duration_ms": 123000}, age_sec=1)
    _login_admin(client)
    for _ in range(2):  # second read = reload simulation, must be identical
        pub = client.get("/api/public/status").json()["current"]
        assert pub["song_id"] is None  # no queue highlight (MOD-385)
        assert pub["cover_url"] == "http://img/u64"  # large cover on Public Home
        assert pub["cover_url_300"] == "http://img/u300"
        mon = client.get("/api/admin/playback/status").json()["current_track"]
        assert mon["in_queue"] is False
        assert mon["song_id"] is None
        assert mon["cover_url"] == "http://img/u64"  # monitoring page cover
        assert mon["cover_url_300"] == "http://img/u300"


# --- MOD-356: event list carries the cached playlist name ---


def test_events_list_includes_playlist_name_once_then_cached(client, mdb, monkeypatch):
    import app.routes.admin_event as admin_event_mod
    import app.services.playback as pb

    calls = {"n": 0}

    class FakeSpotifyClient:
        async def get_playlist(self, playlist_id, token, offset=0, limit=100):
            calls["n"] += 1
            return {"id": playlist_id, "name": "Party-Playlist"}

    async def fake_token(db, account, client=None):
        return "tok"

    monkeypatch.setattr(pb, "get_valid_token", fake_token)
    monkeypatch.setattr(admin_event_mod, "SpotifyClient", FakeSpotifyClient)
    _login_admin(client)
    r1 = client.get("/api/admin/events")
    assert r1.status_code == 200
    assert r1.json()["events"][0]["active_playlist_name"] == "Party-Playlist"
    assert calls["n"] == 1
    r2 = client.get("/api/admin/events")
    assert r2.json()["events"][0]["active_playlist_name"] == "Party-Playlist"
    assert calls["n"] == 1  # cached in AppSetting, no repeated Spotify call
    assert mdb.get(AppSetting, "playlist_name_pl1").value == "Party-Playlist"


def test_events_list_playlist_name_falls_back_to_none_without_token(client, mdb, monkeypatch):
    import app.services.playback as pb

    async def no_token(db, account, client=None):
        return None

    monkeypatch.setattr(pb, "get_valid_token", no_token)
    _login_admin(client)
    r = client.get("/api/admin/events")
    assert r.status_code == 200
    assert r.json()["events"][0]["active_playlist_name"] is None  # UI falls back to the id


# --- MOD-357: heartbeat song change triggers an immediate watchdog tick ---


def test_heartbeat_song_change_triggers_immediate_watchdog_tick(client, mdb, monkeypatch):
    from app.scheduler import jobs

    triggered = {"n": 0}
    monkeypatch.setattr(jobs, "request_watchdog_tick", lambda: triggered.__setitem__("n", triggered["n"] + 1) or True)
    device = PlaybackDevice(name="pc", device_token_hash=playback_svc.hash_token("tok"), created_at=to_iso(datetime.now(timezone.utc)))
    mdb.add(device)
    mdb.commit()
    heavy = {"spotify_process_status": "running", "playback": {"playing": True, "title": "Song A", "artist": "X", "position_ms": 1},
             "audio_devices": [{"id": "d1", "name": "Spk", "is_default": True}], "default_device": "d1"}
    assert client.post("/api/device/heartbeat", json=heavy, headers={"X-Device-Token": "tok"}).status_code == 200
    assert triggered["n"] == 1  # first report counts as a change (previous empty)
    light = {"spotify_process_status": "running", "playback": {"playing": True, "title": "Song A", "artist": "X", "position_ms": 2}}
    assert client.post("/api/device/heartbeat", json=light, headers={"X-Device-Token": "tok"}).status_code == 200
    assert triggered["n"] == 1  # unchanged song -> no tick
    changed = {"spotify_process_status": "running", "playback": {"playing": True, "title": "Song B", "artist": "X", "position_ms": 3}}
    assert client.post("/api/device/heartbeat", json=changed, headers={"X-Device-Token": "tok"}).status_code == 200
    assert triggered["n"] == 2  # MOD-357: song change -> immediate tick


# --- R1: a song change merges the daemon's immediate get_state (flat response form) ---


def test_heartbeat_song_change_merges_immediate_get_state(client, mdb, monkeypatch):
    """R1 root cause: the daemon's get_state response is flat (state.title/artist/...),
    but the merge looked for state["playback"], so the fresh report was never merged and
    the stale song stayed in last_report_json until the watchdog tick. The immediate call
    now also runs on its own short session instead of the request session across threads."""
    from app.models import Song

    event = mdb.execute(select(Event).where(Event.status == "active")).scalars().first()
    mdb.add(Song(event_id=event.id, spotify_track_id="b" * 22, title="Song B", artist="X",
                 duration_ms=200000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                 position_in_playlist=1))
    mdb.commit()
    device = PlaybackDevice(name="pc", device_token_hash=playback_svc.hash_token("tok"),
                            listener_address="127.0.0.1:9753", created_at=to_iso(datetime.now(timezone.utc)))
    mdb.add(device)
    mdb.commit()

    async def fake_daemon_action(db, device_id, action, actor_id, args=None, client=None):
        # the exact flat response form the daemon listener returns for get_state
        assert action == "get_state"
        return {"ok": True, "state": {"playing": True, "title": "Song B", "artist": "X", "position_ms": 0,
                                        "duration_ms": 200000, "shuffle": False, "loop": None}}

    monkeypatch.setattr("app.services.playback.daemon_client.daemon_action", fake_daemon_action)
    # the immediate call uses its own short session - bind it to the test engine
    monkeypatch.setattr("app.db.get_session_factory", lambda: sessionmaker(bind=mdb.bind, autoflush=False, expire_on_commit=False))

    # first report: the payload still carries the previous song, the daemon already moved on
    r = client.post("/api/device/heartbeat", json={"spotify_process_status": "running", "playback": {"playing": True, "title": "Song A", "artist": "X", "position_ms": 199000}, "audio_devices": [{"id": "d1", "name": "Spk", "is_default": True}], "default_device": "d1"}, headers={"X-Device-Token": "tok"})
    assert r.status_code == 200
    # D-630: with the app's main loop running (TestClient), the immediate get_state runs as
    # a fire-and-forget background task that merges the fresh report into last_report_json -
    # it lands while the loop iterates on the next requests, so poll until it is visible
    import time as _time

    deadline = _time.monotonic() + 10
    report = {}
    while _time.monotonic() < deadline:
        client.get("/api/public/status")  # advances the app loop so the background task runs
        mdb.expire_all()
        dev = mdb.execute(select(PlaybackDevice)).scalars().first()
        report = json.loads(dev.last_report_json)
        if report.get("playback", {}).get("title") == "Song B":
            break
    assert report["playback"]["title"] == "Song B"  # merged from the immediate get_state, not the payload's Song A
    assert report["playback"]["position_ms"] == 0  # playhead snaps to the new song
    pub = client.get("/api/public/status").json()
    assert pub["current"]["title"] == "Song B"
    assert pub["current"]["song_id"] is not None


def test_request_watchdog_tick_runs_once_and_blocks_while_in_flight(monkeypatch):
    import time as _time

    from app.scheduler import jobs

    calls = {"n": 0}

    async def fake_tick(db, client, now=None):
        calls["n"] += 1
        _time.sleep(0.2)  # keep the tick in flight for a moment
        return {"ts": "x", "warnings": []}

    monkeypatch.setattr(jobs, "watchdog_tick", fake_tick)
    monkeypatch.setattr(jobs, "_watchdog_trigger_enabled", True)  # undo the S-03 test stub
    assert jobs.request_watchdog_tick() is True
    assert jobs.request_watchdog_tick() is False  # in-flight guard: no tick pile-up
    for _ in range(100):
        if jobs._watchdog_trigger_lock.acquire(blocking=False):
            jobs._watchdog_trigger_lock.release()
            break
        _time.sleep(0.05)
    assert calls["n"] == 1


# --- MOD-364: four-state queue_state (ok / foreign_playlist / manual_queue / unknown) ---


def _set_watchdog(mdb, extra: dict):
    base = {"ts": to_iso(datetime.now(timezone.utc)), "warnings": [], "playing": True, "current_track": "t1", "progress_ms": 1000}
    base.update(extra)
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps(base)))
    mdb.commit()


def _queue_state_via_endpoints(client, mdb):
    _login_admin(client)
    mon = client.get("/api/admin/playback/status").json()["current_track"]
    pub = client.get("/api/public/status").json()["current"]
    return mon, pub


def test_queue_state_ok_with_artist_chain_daemon_report(client, mdb):
    # Song.artist holds the full chain, the daemon reports only the first artist
    _seed_song(mdb, artist="K\u00fcnstler, Zweiter K\u00fcnstler")
    _seed_device(mdb, {"playing": True, "title": "Testlied", "artist": "K\u00fcnstler", "position_ms": 1000}, age_sec=1)
    _set_watchdog(mdb, {"context_uri": "spotify:playlist:pl1"})
    mon, pub = _queue_state_via_endpoints(client, mdb)
    assert mon["queue_state"] == "ok" and mon["in_queue"] is True
    assert pub["queue_state"] == "ok"
    assert mon["added_by"] is None  # privileged seed song


def test_queue_state_ok_with_display_name_added_by(client, mdb):
    from app.models import Song, User

    user = mdb.execute(__import__("sqlalchemy").select(User).where(User.username == "admin")).scalar_one()
    mdb.add(Song(event_id=1, spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000, added_by_user_id=user.id, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=1))
    mdb.commit()
    _seed_device(mdb, {"playing": True, "title": "Testlied", "artist": "K\u00fcnstler", "position_ms": 1000}, age_sec=1)
    mon, pub = _queue_state_via_endpoints(client, mdb)
    assert mon["queue_state"] == "ok"
    assert mon["added_by"] == "admin" == pub["added_by"]  # MOD-365: display name on both pages


def test_queue_state_foreign_playlist(client, mdb):
    _seed_song(mdb)
    # MOD-375: the playing track is NOT in the queue; the context is a foreign playlist
    _seed_device(mdb, {"playing": True, "title": "Fremdlied", "artist": "Unbekannt", "position_ms": 1000}, age_sec=1)
    _set_watchdog(mdb, {"current_track": "tX", "context_uri": "spotify:playlist:other", "foreign_context": True})
    mon, pub = _queue_state_via_endpoints(client, mdb)
    assert mon["queue_state"] == "foreign_playlist" and pub["queue_state"] == "foreign_playlist"
    assert mon["in_queue"] is False


def test_queue_state_manual_queue(client, mdb):
    _seed_song(mdb)
    # track really not in the Song table (title/artist and watchdog id match nothing), context = event playlist
    _seed_device(mdb, {"playing": True, "title": "Manuell", "artist": "Jemand", "position_ms": 1000}, age_sec=1)
    _set_watchdog(mdb, {"current_track": "tX", "context_uri": "spotify:playlist:pl1"})
    mon, pub = _queue_state_via_endpoints(client, mdb)
    assert mon["queue_state"] == "manual_queue" and pub["queue_state"] == "manual_queue"


def test_queue_state_unknown_without_context(client, mdb):
    _seed_song(mdb)
    _seed_device(mdb, {"playing": True, "title": "Manuell", "artist": "Jemand", "position_ms": 1000}, age_sec=1)
    _set_watchdog(mdb, {"current_track": "tX"})  # no context_uri at all, no id match
    mon, pub = _queue_state_via_endpoints(client, mdb)
    assert mon["queue_state"] == "unknown" and pub["queue_state"] == "unknown"


# --- MOD-375: decision tree - watchdog.current_track in the queue wins over a non-matching daemon title ---


def test_queue_state_ok_via_watchdog_current_track_with_non_matching_daemon_title(client, mdb):
    _seed_song(mdb)  # t1 in the queue
    # daemon title/artist match nothing, but the watchdog current_track is in the queue, context = playlist
    _seed_device(mdb, {"playing": True, "title": "Manuell", "artist": "Jemand", "position_ms": 1000}, age_sec=1)
    _set_watchdog(mdb, {"current_track": "t1", "context_uri": "spotify:playlist:pl1"})
    mon, pub = _queue_state_via_endpoints(client, mdb)
    assert mon["queue_state"] == "ok" and mon["in_queue"] is True  # no manual_queue hint may be derived
    assert pub["queue_state"] == "ok"


def test_queue_state_playlist_uri_built_via_parse_playlist_id(client, mdb):
    # MOD-375: active_playlist_id as a full link must still match context spotify:playlist:pl1
    from sqlalchemy import select as _select

    from app.models import Event as _Event

    _seed_song(mdb)
    event = mdb.execute(_select(_Event).where(_Event.status == "active")).scalar_one()
    event.active_playlist_id = "https://open.spotify.com/playlist/pl1?si=abc"
    mdb.commit()
    _seed_device(mdb, {"playing": True, "title": "Manuell", "artist": "Jemand", "position_ms": 1000}, age_sec=1)
    _set_watchdog(mdb, {"current_track": "tX", "context_uri": "spotify:playlist:pl1"})
    mon, pub = _queue_state_via_endpoints(client, mdb)
    assert mon["queue_state"] == "manual_queue" and pub["queue_state"] == "manual_queue"  # context recognized as the event playlist
    # spotify: URI form of active_playlist_id works as well
    event.active_playlist_id = "spotify:playlist:pl1"
    mdb.commit()
    mon, pub = _queue_state_via_endpoints(client, mdb)
    assert mon["queue_state"] == "manual_queue" and pub["queue_state"] == "manual_queue"


# --- D-102: client shuffle/loop from both sources in the monitoring status ---


def test_monitoring_shuffle_loop_from_watchdog_and_fresh_daemon(client, mdb):
    _seed_song(mdb)
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({
        "warnings": [], "playing": True, "current_track": "t1",
        "shuffle_state": True, "repeat_state": "context",
    })))
    mdb.commit()
    _seed_device(mdb, {"playing": True, "title": "Testlied", "artist": "K\u00fcnstler", "position_ms": 1000, "shuffle": False, "loop": "track"}, age_sec=1)
    _login_admin(client)
    sl = client.get("/api/admin/playback/status").json()["shuffle_loop"]
    # Web API repeat_state "context" is mapped to the loop vocabulary "playlist"
    assert sl["web_api"] == {"shuffle": True, "loop": "playlist"}
    assert sl["daemon"] == {"shuffle": False, "loop": "track"}


def test_monitoring_shuffle_loop_daemon_null_when_report_stale_or_absent(client, mdb):
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({
        "warnings": [], "shuffle_state": False, "repeat_state": "off",
    })))
    mdb.commit()
    _seed_song(mdb)
    _seed_device(mdb, {"playing": True, "title": "Testlied", "artist": "K\u00fcnstler", "position_ms": 1, "shuffle": True, "loop": "playlist"}, age_sec=600)
    _login_admin(client)
    sl = client.get("/api/admin/playback/status").json()["shuffle_loop"]
    assert sl["web_api"] == {"shuffle": False, "loop": "off"}
    assert sl["daemon"] == {"shuffle": None, "loop": None}  # stale report -> no daemon values


def test_monitoring_shuffle_loop_daemon_from_fresh_report_without_title(client, mdb):
    """B5: a fresh daemon report delivers shuffle/loop even when no title is playing;
    with a stale/offline daemon the Web API values remain the fallback."""
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({
        "warnings": [], "shuffle_state": True, "repeat_state": "off",
    })))
    mdb.commit()
    # fresh report, playback dict without title (nothing playing right now)
    _seed_device(mdb, {"playing": False, "shuffle": True, "loop": "playlist"}, age_sec=1)
    _login_admin(client)
    sl = client.get("/api/admin/playback/status").json()["shuffle_loop"]
    assert sl["daemon"] == {"shuffle": True, "loop": "playlist"}  # B5: daemon wins although no title
    assert sl["web_api"] == {"shuffle": True, "loop": "off"}


def test_monitoring_shuffle_loop_nulls_without_any_source(client, mdb):
    _login_admin(client)
    sl = client.get("/api/admin/playback/status").json()["shuffle_loop"]
    assert sl["web_api"] == {"shuffle": None, "loop": None}
    assert sl["daemon"] == {"shuffle": None, "loop": None}


# --- D-513: cover_urls (all album images) + large-cover selection (> 300 px) ---


def test_d513_pick_cover_large_selection():
    from app.services.playlist import large_cover_url, parse_cover_urls, pick_cover_large, serialize_cover_urls

    images = [{"url": "u640", "width": 640, "height": 640}, {"url": "u300", "width": 300, "height": 300}, {"url": "u64", "width": 64, "height": 64}]
    # smallest source with width > 300 (usually 640x640)
    assert pick_cover_large(images) == "u640"
    assert pick_cover_large([{"url": "u640", "width": 640}, {"url": "u600", "width": 600}]) == "u600"
    # fallback: largest available when nothing is > 300
    assert pick_cover_large([{"url": "u300", "width": 300}, {"url": "u64", "width": 64}]) == "u300"
    assert pick_cover_large([]) is None
    assert pick_cover_large([{"url": "u?", "width": None}]) == "u?"
    # serialize/parse roundtrip, entries without url dropped
    raw = serialize_cover_urls(images + [{"width": 10}])
    assert parse_cover_urls(raw) == images
    assert serialize_cover_urls([]) is None
    assert parse_cover_urls(None) == []
    assert parse_cover_urls("{broken") == []

    class Row:
        cover_urls = serialize_cover_urls(images)

    assert large_cover_url(Row()) == "u640"
    assert large_cover_url(None) is None


def test_d513_migrate_adds_cover_urls_column_idempotent():
    from sqlalchemy import create_engine, text

    from app.db import _migrate
    from app.models import TrackCache  # noqa: F401  (register tables)

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    # simulate an old track_cache table without cover_urls
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE track_cache DROP COLUMN cover_urls"))
    _migrate(engine)
    with engine.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(track_cache)"))]
    assert "cover_urls" in cols
    _migrate(engine)  # second run must be a no-op
    with engine.connect() as conn:
        cols2 = [r[1] for r in conn.execute(text("PRAGMA table_info(track_cache)"))]
    assert cols2 == cols


def test_d513_backfill_cover_urls_fills_null_rows_exactly_once(mdb, monkeypatch):
    import asyncio

    from app.models import TrackCache
    from app.services import playback as pb

    mdb.add(TrackCache(spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=1000,
                      cover_url="http://img/t1-64", cover_url_300="http://img/t1-300", cover_urls=None,
                      fetched_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()
    calls = {"n": 0}

    class FakeSpotifyClient:
        async def get_track(self, track_id, token):
            calls["n"] += 1
            return {"id": track_id, "name": "Testlied", "artists": [{"name": "K\u00fcnstler"}], "duration_ms": 1000,
                    "album": {"images": [{"url": "http://img/t1-640", "width": 640}, {"url": "http://img/t1-300", "width": 300}, {"url": "http://img/t1-64", "width": 64}]}}

    async def fake_token(db, account, client=None):
        return "tok"

    monkeypatch.setattr(pb, "get_valid_token", fake_token)
    monkeypatch.setattr("app.spotify.client.SpotifyClient", FakeSpotifyClient)
    asyncio.run(pb.backfill_cover_urls(mdb, ["t1"]))
    assert calls["n"] == 1  # exactly one get_track per affected track (no bulk refetch storm)
    row = mdb.get(TrackCache, "t1")
    assert row.cover_urls is not None and "t1-640" in row.cover_urls
    asyncio.run(pb.backfill_cover_urls(mdb, ["t1"]))  # filled now -> no second call
    assert calls["n"] == 1
    asyncio.run(pb.backfill_cover_urls(mdb, []))  # empty input: no-op, never raises
    assert calls["n"] == 1


def test_d513_public_status_serves_cover_url_large(client, mdb, monkeypatch):
    import asyncio

    from app.models import Song, TrackCache
    from app.services import playback as pb
    from app.services.playlist import serialize_cover_urls

    now = to_iso(datetime.now(timezone.utc))
    images = [{"url": "http://img/t1-640", "width": 640}, {"url": "http://img/t1-300", "width": 300}, {"url": "http://img/t1-64", "width": 64}]
    mdb.add(Song(event_id=1, spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000, added_by_user_id=None, added_at=now, position_in_playlist=1))
    mdb.add(TrackCache(spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000,
                      cover_url="http://img/t1-64", cover_url_300="http://img/t1-300", cover_urls=serialize_cover_urls(images), fetched_at=now))
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "t1", "progress_ms": 5, "warnings": []})))
    mdb.commit()
    pub = client.get("/api/public/status").json()
    # D-513: current and queue carry the large source (smallest > 300 px = 640x640)
    assert pub["current"]["cover_url_large"] == "http://img/t1-640"
    assert pub["queue"][0]["cover_url_large"] == "http://img/t1-640"
    assert pub["current"]["cover_url_300"] == "http://img/t1-300"


def test_d513_monitoring_current_track_cover_url_large(client, mdb):
    from app.models import TrackCache
    from app.services.playlist import serialize_cover_urls

    now = datetime.now(timezone.utc)
    images = [{"url": "http://img/t1-640", "width": 640}, {"url": "http://img/t1-300", "width": 300}]
    _seed_song(mdb)
    mdb.add(TrackCache(spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000,
                       cover_url="http://img/t1-64", cover_url_300="http://img/t1-300", cover_urls=serialize_cover_urls(images),
                       fetched_at=to_iso(now)))
    _seed_device(mdb, {"playing": True, "title": "Testlied", "artist": "K\u00fcnstler", "position_ms": 1000, "duration_ms": 200000}, age_sec=1)
    mdb.commit()
    _login_admin(client)
    ct = client.get("/api/admin/playback/status").json()["current_track"]
    assert ct["cover_url_large"] == "http://img/t1-640"
    assert ct["cover_url_300"] == "http://img/t1-300"


# --- D-514: GET /api/admin/events/{id}/reset-preview (no persistence, error codes) ---


def test_d514_reset_preview_fixed_mode_without_persistence(client, mdb, monkeypatch):
    from app.services import reset_time

    _login_admin(client)
    settings_before = mdb.execute(__import__("sqlalchemy").select(__import__("app.models", fromlist=["AppSetting"]).AppSetting)).all()
    res = client.get("/api/admin/events/1/reset-preview?source=fixed&fixed_time=07:30")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["source"] == "fixed" and body["error"] is None and body["ts"] is not None
    assert "T07:30" in body["ts"]
    # no persistence: no SunriseTime row, no AppSetting write
    from app.models import AppSetting, SunriseTime

    assert mdb.execute(__import__("sqlalchemy").select(SunriseTime)).all() == []
    settings_after = mdb.execute(__import__("sqlalchemy").select(AppSetting)).all()
    assert len(settings_after) == len(settings_before)


def test_d514_reset_preview_validation_and_404(client, mdb):
    _login_admin(client)
    assert client.get("/api/admin/events/1/reset-preview?source=bogus").status_code == 422
    assert client.get("/api/admin/events/1/reset-preview?source=fixed&fixed_time=99:99").status_code == 422
    assert client.get("/api/admin/events/999/reset-preview").status_code == 404


def test_d514_reset_preview_sunrise_mocked_and_ephemeris_missing(client, mdb, monkeypatch):
    from datetime import datetime, timezone as tz

    from app.services import reset_time

    _login_admin(client)
    fixed = datetime(2026, 6, 21, 2, 43, tzinfo=tz.utc)
    monkeypatch.setattr(reset_time, "sunrise_utc", lambda *a, **k: fixed)
    monkeypatch.setattr(reset_time, "ephemeris_available", lambda: True)
    body = client.get("/api/admin/events/1/reset-preview?source=sunrise").json()
    assert body["ts"] == fixed.isoformat() and body["source"] == "sunrise" and body["error"] is None
    # ephemeris missing + no rise -> ts null with error code, no 500
    monkeypatch.setattr(reset_time, "sunrise_utc", lambda *a, **k: None)
    monkeypatch.setattr(reset_time, "ephemeris_available", lambda: False)
    body = client.get("/api/admin/events/1/reset-preview?source=sunrise").json()
    assert body["ts"] is None and body["error"] == "ephemeris_missing"


def test_d514_reset_preview_kad_weather_down_and_mars_lock_not_written(client, mdb, monkeypatch):
    from datetime import datetime, timedelta, timezone as tz

    from app.models import AppSetting
    from app.services import reset_time

    _login_admin(client)

    def boom(*a, **k):
        raise RuntimeError("open-meteo down")

    monkeypatch.setattr(reset_time, "fetch_hourly_temps", boom)
    body = client.get("/api/admin/events/1/reset-preview?source=kad_sun").json()
    assert body["ts"] is None and body["error"] == "weather_unavailable"

    # kad_mars frost-day fallback: same rise twice, but the double-use lock must NOT
    # be written (db=None in the preview)
    today = datetime.now(timezone.utc).date()
    hours = [datetime(today.year, today.month, today.day) + timedelta(hours=i) for i in range(24)]
    monkeypatch.setattr(reset_time, "fetch_hourly_temps", lambda *a, **k: (hours, [10.0] * 24))  # flat -> frost day
    rise = datetime.now(tz.utc).replace(microsecond=0) + timedelta(hours=3)
    monkeypatch.setattr(reset_time, "body_rise_utc", lambda *a, **k: rise)
    monkeypatch.setattr(reset_time, "ephemeris_available", lambda: True)
    b1 = client.get("/api/admin/events/1/reset-preview?source=kad_mars").json()
    b2 = client.get("/api/admin/events/1/reset-preview?source=kad_mars").json()
    assert b1["ts"] == rise.isoformat() and b2["ts"] == rise.isoformat()  # no lock -> same rise
    assert mdb.get(AppSetting, "last_mars_fallback_1") is None  # nothing persisted


# --- D-515: tonality (audio-features key/mode) as Camelot data ---


def test_d515_quota_family_and_client_method():
    from app.spotify.quota import FAMILY_AUDIO_FEATURES, endpoint_family

    assert FAMILY_AUDIO_FEATURES == "audio_features"
    assert endpoint_family("/audio-features/abc") == "audio_features"
    assert endpoint_family("/audio-analysis/abc") == "audio_analysis"
    from app.spotify.client import SpotifyClient

    assert hasattr(SpotifyClient, "get_audio_features")


def test_d515_migrate_adds_track_key_mode_idempotent():
    from sqlalchemy import create_engine, text

    from app.db import Base, _migrate
    from app.models import TrackCache  # noqa: F401

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE track_cache DROP COLUMN track_key"))
        conn.execute(text("ALTER TABLE track_cache DROP COLUMN track_mode"))
    _migrate(engine)
    with engine.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(track_cache)"))]
    assert "track_key" in cols and "track_mode" in cols
    _migrate(engine)  # idempotent
    with engine.connect() as conn:
        assert [r[1] for r in conn.execute(text("PRAGMA table_info(track_cache)"))] == cols


def test_d515_backfill_audio_features_fills_once_and_403_sentinel(mdb, monkeypatch):
    import asyncio

    from app.models import TrackCache
    from app.services import playback as pb
    from app.spotify.client import ForbiddenError

    mdb.add(TrackCache(spotify_track_id="t1", title="A", artist="B", duration_ms=1, cover_url=None,
                      cover_url_300=None, fetched_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()
    calls = {"n": 0}

    class FakeClient:
        async def get_audio_features(self, track_id, token):
            calls["n"] += 1
            return {"key": 9, "mode": 0}  # A-Moll -> 9A

    async def fake_token(db, account, client=None):
        return "tok"

    monkeypatch.setattr(pb, "get_valid_token", fake_token)
    monkeypatch.setattr("app.spotify.client.SpotifyClient", FakeClient)
    asyncio.run(pb.backfill_audio_features(mdb, ["t1"]))
    assert calls["n"] == 1
    row = mdb.get(TrackCache, "t1")
    assert row.track_key == 9 and row.track_mode == 0
    asyncio.run(pb.backfill_audio_features(mdb, ["t1"]))  # filled -> no second call
    assert calls["n"] == 1
    assert pb.track_key_of(row) == {"key": 9, "mode": 0}

    # permanent 403 (endpoint closed since 27.11.2024): sentinel -1, no crash, no retry spam
    mdb.add(TrackCache(spotify_track_id="t2", title="C", artist="D", duration_ms=1, cover_url=None,
                      cover_url_300=None, fetched_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()

    class ForbiddenClient:
        async def get_audio_features(self, track_id, token):
            calls["n"] += 1
            raise ForbiddenError()

    monkeypatch.setattr("app.spotify.client.SpotifyClient", ForbiddenClient)
    asyncio.run(pb.backfill_audio_features(mdb, ["t2"]))
    row2 = mdb.get(TrackCache, "t2")
    assert row2.track_key == pb.TRACK_KEY_FORBIDDEN and row2.track_mode is None
    assert pb.track_key_of(row2) is None  # no display
    asyncio.run(pb.backfill_audio_features(mdb, ["t2"]))
    assert calls["n"] == 2  # sentinel set -> no further calls


def test_d515_waveforms_endpoint_keys_and_status_waveform_key_api_mode(client, mdb, monkeypatch):
    from app.models import Song, TrackCache
    from app.services.playback import backfill_audio_features  # noqa: F401

    now = to_iso(datetime.now(timezone.utc))
    mdb.add(Song(event_id=1, spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000, added_by_user_id=None, added_at=now, position_in_playlist=1))
    mdb.add(TrackCache(spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000,
                      cover_url="http://img/t1", cover_url_300="http://img/t1-300", track_key=0, track_mode=1, fetched_at=now))
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "t1", "progress_ms": 5, "warnings": []})))
    mdb.commit()
    # D-518: keys come from Spotify audio-features ONLY in mode "api"
    import app.routes.public as pub_routes
    from types import SimpleNamespace

    monkeypatch.setattr("app.routes.public.get_settings", lambda: SimpleNamespace(waveform_source="api"))
    pub = client.get("/api/public/status").json()
    assert pub["current"]["waveform_key"] == {"key": 0, "mode": 1}  # C-Dur -> 8B
    wf = client.get("/api/public/waveforms?ids=t1").json()
    assert wf["keys"]["t1"] == {"key": 0, "mode": 1}


def test_d518_no_audio_features_anywhere_in_daemon_mode(client, mdb, monkeypatch):
    """D-518: in waveform_source mode "daemon" no audio-features call is triggered at
    all (0 calls in the metrics family audio_features), the keys map stays empty and
    the status/SSE waveform_key is null - the tonality comes from the daemon (D-519)."""
    from app.models import Song, TrackCache
    from app.spotify import metrics
    from app.spotify.client import SpotifyClient

    now = to_iso(datetime.now(timezone.utc))
    mdb.add(Song(event_id=1, spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000, added_by_user_id=None, added_at=now, position_in_playlist=1))
    # track_key NULL: the api-mode backfill would fetch it - in daemon mode it must not
    mdb.add(TrackCache(spotify_track_id="t1", title="Testlied", artist="K\u00fcnstler", duration_ms=200000,
                      cover_url="http://img/t1", cover_url_300="http://img/t1-300", track_key=None, track_mode=None, fetched_at=now))
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps({"current_track": "t1", "progress_ms": 5, "warnings": []})))
    mdb.commit()
    import app.routes.public as pub_routes
    from types import SimpleNamespace

    monkeypatch.setattr("app.routes.public.get_settings", lambda: SimpleNamespace(waveform_source="daemon"))
    metric_calls = []
    monkeypatch.setattr(metrics, "record_call", lambda family, outcome: metric_calls.append(family))

    def forbidden_get_audio_features(self, track_id, token):
        raise AssertionError("get_audio_features must never be called in daemon mode (S-03/D-518)")

    monkeypatch.setattr(SpotifyClient, "get_audio_features", forbidden_get_audio_features)
    pub = client.get("/api/public/status").json()
    assert pub["current"]["waveform_key"] is None
    wf = client.get("/api/public/waveforms?ids=t1").json()
    assert wf["keys"].get("t1") is None
    assert "audio_features" not in metric_calls
    # the cache row is untouched (no backfill ran)
    assert mdb.get(TrackCache, "t1").track_key is None


# --- D-516: persistent daemon client, waveform_record whitelist + record push ---


def test_d516_daemon_action_reuses_one_http_client(client, mdb, monkeypatch):
    import app.services.playback as pb

    device = PlaybackDevice(
        name="pc", device_token_hash=playback_svc.hash_token("tok"),
        last_seen=to_iso(datetime.now(timezone.utc)), listener_address="10.0.0.9:9753",
        spotify_process_status="running", restart_on_exit=1, created_at=to_iso(datetime.now(timezone.utc)),
    )
    mdb.add(device)
    mdb.commit()
    playback_svc.remember_device_token(device.id, "tok")
    created = {"n": 0}

    class CountingClient:
        def __init__(self, *a, **kw):
            created["n"] += 1
            self.is_closed = False

        async def post(self, url, json=None, headers=None):
            class R:
                status_code = 200

                def json(self):
                    return {"ok": True}

            return R()

    monkeypatch.setattr(pb.httpx, "AsyncClient", CountingClient)
    pb._daemon_http_client = None
    pb._daemon_http_client_loop = None
    try:
        import asyncio

        async def three_calls():
            for _ in range(3):
                await pb.daemon_action(mdb, device.id, "list_devices", None, None)

        # D-516: within ONE event loop the persistent client is reused
        asyncio.run(three_calls())
        assert created["n"] == 1, f"D-516: expected ONE persistent daemon client per loop, got {created['n']}"
        # D-517: a different loop never reuses the foreign client (cross-loop use of an
        # AsyncClient fails with "Event loop is closed") - it gets its own client
        asyncio.run(pb.daemon_action(mdb, device.id, "list_devices", None, None))
        assert created["n"] == 2, f"D-517: expected a fresh client per loop, got {created['n']}"
    finally:
        pb._daemon_http_client = None
        pb._daemon_http_client_loop = None


def test_d516_daemon_route_whitelists_waveform_record(client, mdb):
    _login_admin(client)
    # waveform_record passes the whitelist (reaches daemon_action -> no_device, not 422)
    r = client.post("/api/admin/playback/daemon/1/waveform_record", json={"args": {"spotify_track_id": "t1", "duration_ms": 1000, "mode": "initial"}})
    assert r.status_code == 200
    assert r.json()["error"]["code"] == "no_device"
    assert client.post("/api/admin/playback/daemon/1/bogus", json={}).status_code == 422


def test_d516_request_waveform_record_push_calls_daemon_action(monkeypatch):
    import time as _time

    from app.scheduler import jobs

    calls = []

    async def fake_daemon_action(db, device_id, action, actor_id, args=None, client=None):
        calls.append((device_id, action, args))
        return {"ok": True}

    import app.services.playback as pb

    monkeypatch.setattr(pb, "daemon_action", fake_daemon_action)
    # the push resolves daemon_action via the jobs module import inside _run -> patch there
    monkeypatch.setattr("app.scheduler.jobs.daemon_action", fake_daemon_action, raising=False)
    args = {"spotify_track_id": "t1", "duration_ms": 1000, "mode": "initial"}
    assert jobs.request_waveform_record_push(7, args) is True
    # wait for the background thread (in-flight lock released again)
    deadline = _time.time() + 5
    while _time.time() < deadline and not calls:
        _time.sleep(0.05)
    assert calls and calls[0][0] == 7 and calls[0][1] == "waveform_record" and calls[0][2] == args
    # a second immediate call while in flight is skipped, afterwards possible again
    deadline = _time.time() + 5
    while _time.time() < deadline and jobs._record_push_lock.locked():
        _time.sleep(0.05)


# --- D-517: loop-safe background daemon calls (no cross-loop httpx client use) ---


def _d517_daemon_server(monkeypatch):
    """Local HTTP server standing in for the daemon listener + a test DB whose session
    factory is shared with the background threads (StaticPool: one connection)."""
    import json as _json
    import threading
    from datetime import datetime, timezone
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base
    from app.models import PlaybackDevice
    from app.services.playback import hash_token, remember_device_token
    from app.timeutil import to_iso

    hits = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            hits.append(_json.loads(self.rfile.read(length) or b"{}"))
            payload = _json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr("app.db.get_session_factory", lambda: factory)
    db = factory()
    now = to_iso(datetime.now(timezone.utc))
    device = PlaybackDevice(
        name="pc", device_token_hash=hash_token("tok"), last_seen=now,
        spotify_process_status="running", last_report_json=None, restart_on_exit=1,
        listener_address=f"127.0.0.1:{port}", created_at=now,
    )
    db.add(device)
    db.commit()
    remember_device_token(device.id, "tok")
    return srv, hits, device


def _wait_for(predicate, timeout=5.0):
    import time as _time

    deadline = _time.time() + timeout
    while _time.time() < deadline and not predicate():
        _time.sleep(0.05)
    return predicate()


def test_d517_two_record_pushes_in_separate_asyncio_run_loops_both_succeed(monkeypatch):
    """D-517 regression: two consecutive waveform_record pushes, each in its own
    asyncio.run loop (no main loop registered), must both reach the daemon - the old
    code reused the module-global client across loops and failed with
    'Event loop is closed'."""
    import app.services.playback as pb
    from app.scheduler import jobs

    srv, hits, device = _d517_daemon_server(monkeypatch)
    monkeypatch.setattr(jobs, "_main_loop", None)  # fallback path: fresh client per loop
    old_client, old_loop = pb._daemon_http_client, pb._daemon_http_client_loop
    pb._daemon_http_client = None
    pb._daemon_http_client_loop = None
    args = {"spotify_track_id": "t1", "duration_ms": 1000, "mode": "initial"}
    try:
        assert jobs.request_waveform_record_push(device.id, args) is True
        assert _wait_for(lambda: len(hits) >= 1), "first push never reached the daemon"
        assert jobs.request_waveform_record_push(device.id, args) is True
        assert _wait_for(lambda: len(hits) >= 2), "second push (separate loop) never reached the daemon"
        assert all(h.get("command") == "waveform_record" for h in hits)
    finally:
        pb._daemon_http_client = old_client
        pb._daemon_http_client_loop = old_loop
        jobs.set_main_loop(None)
        srv.shutdown()


def test_d517_record_push_scheduled_on_main_loop_reuses_shared_client(monkeypatch):
    """D-517: with a running main loop (FastAPI lifespan) the push is scheduled on it
    via run_coroutine_threadsafe and uses the persistent shared daemon client - both
    pushes arrive and exactly one shared client exists."""
    import asyncio
    import threading

    import app.services.playback as pb
    from app.scheduler import jobs

    srv, hits, device = _d517_daemon_server(monkeypatch)
    old_client, old_loop = pb._daemon_http_client, pb._daemon_http_client_loop
    pb._daemon_http_client = None
    pb._daemon_http_client_loop = None
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    jobs.set_main_loop(loop)
    args = {"spotify_track_id": "t1", "duration_ms": 1000, "mode": "initial"}
    try:
        assert jobs.request_waveform_record_push(device.id, args) is True
        assert _wait_for(lambda: len(hits) >= 1), "first push never reached the daemon"
        assert jobs.request_waveform_record_push(device.id, args) is True
        assert _wait_for(lambda: len(hits) >= 2), "second push never reached the daemon"
        assert pb._daemon_http_client is not None
        assert pb._daemon_http_client_loop is loop  # shared client lives on the main loop
        if pb._daemon_http_client is not None:
            asyncio.run_coroutine_threadsafe(pb._daemon_http_client.aclose(), loop).result(timeout=5)
    finally:
        pb._daemon_http_client = old_client
        pb._daemon_http_client_loop = old_loop
        jobs.set_main_loop(None)
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=5)
        srv.shutdown()
