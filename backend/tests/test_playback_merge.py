"""Merge of daemon + watchdog playback sources, pause payload, keep-last-known heartbeat (PLA-020..025, PLA-041).

Spotify is never called: a spy on the SpotifyClient records every call and the
public status path must produce zero calls.
"""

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
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-merge.db"

import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-merge.db{_suffix}")
    if _p.exists():
        _p.unlink()

from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import AppSetting, Event, PlayHistory, PlaybackDevice, Song, SpotifyAccount, TrackCache  # noqa: E402
from app.services import playback as playback_svc  # noqa: E402
from app.services.playback import hash_token  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


@pytest.fixture()
def mdb():
    for suffix in ("", "-wal", "-shm"):
        p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-merge-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-merge-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    from tests.conftest import seed_roles

    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(Event(
        name="LAN", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=1)),
        status="active", active_playlist_id="pl1", timezone="UTC", created_at=to_iso(now),
        location_lat=52.5, location_lng=13.4,
    ))
    session.add(Song(event_id=1, spotify_track_id="t1", title="Testlied", artist="Künstler", duration_ms=200000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=1))
    session.add(Song(event_id=1, spotify_track_id="t2", title="Testlied", artist="Künstler", duration_ms=180000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=2))
    session.add(Song(event_id=1, spotify_track_id="t3", title="Anderer", artist="Andere", duration_ms=100000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=3))
    session.add(TrackCache(spotify_track_id="t1", title="Testlied", artist="Künstler", duration_ms=200000, cover_url="http://img/1", fetched_at=to_iso(now)))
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


def _add_device(mdb, report: dict, age_sec: float = 0.0):
    now = datetime.now(timezone.utc)
    dev = PlaybackDevice(
        name="pc", device_token_hash=hash_token("tok"),
        last_seen=to_iso(now - timedelta(seconds=age_sec)),
        spotify_process_status="running", last_report_json=json.dumps(report, ensure_ascii=False),
        restart_on_exit=1, listener_address="192.168.1.5:9753", created_at=to_iso(now),
    )
    mdb.add(dev)
    mdb.commit()
    return dev


def _watchdog(mdb, **kw):
    base = {"ts": to_iso(datetime.now(timezone.utc)), "warnings": [], "playing": True, "current_track": "t3", "progress_ms": 1234}
    base.update(kw)
    mdb.add(AppSetting(key="watchdog_last", value=json.dumps(base)))
    mdb.commit()
    return base


# --- PLA-020: merge source selection ---


def test_merge_fresh_daemon_report_is_primary(mdb):
    _watchdog(mdb)
    _add_device(mdb, {"playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 42000}}, age_sec=1)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "daemon"
    assert state["position_ms"] == 42000
    assert state["is_playing"] is True
    assert state["track_id"] == "t1"  # ambiguous title resolved via watchdog current_track? no -> lowest position
    assert state["observed_at"] is not None
    assert state["stale"] is False


def test_merge_stale_daemon_falls_back_to_web_api(mdb):
    _watchdog(mdb, playing=True, current_track="t3", progress_ms=777)
    _add_device(mdb, {"playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 42000}}, age_sec=600)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "web_api"
    assert state["stale"] is True
    assert state["position_ms"] == 777
    assert state["track_id"] == "t3"
    assert state["title"] == "Anderer"


def test_merge_without_daemon_uses_web_api(mdb):
    _watchdog(mdb, playing=False, paused=True, current_track="t1", progress_ms=999)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "web_api"
    assert state["stale"] is False
    assert state["is_playing"] is False
    assert state["paused"] is True
    assert state["position_ms"] == 999


def test_merge_freshness_threshold_is_config_driven(mdb, monkeypatch):
    from app.config import get_settings

    monkeypatch.delenv("HEARTBEAT_EXPECTED_INTERVAL_SEC", raising=False)
    get_settings.cache_clear()
    _watchdog(mdb)
    _add_device(mdb, {"playback": {"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 5}}, age_sec=10)
    # default expectation 1 s -> threshold max(3*1, 5) = 5 s -> 10 s old is stale
    assert playback_svc.build_current_playback_state(mdb)["source"] == "web_api"
    monkeypatch.setenv("HEARTBEAT_EXPECTED_INTERVAL_SEC", "30")
    get_settings.cache_clear()
    # threshold max(90, 5) = 90 s -> 10 s old is fresh
    assert playback_svc.build_current_playback_state(mdb)["source"] == "daemon"
    get_settings.cache_clear()


# --- PLA-021: daemon track assignment (four cases) ---


def test_match_daemon_track_unique(mdb):
    song = playback_svc.match_daemon_track(mdb, 1, "anderer", "  ANDERE ", None)
    assert song.spotify_track_id == "t3"


def test_match_daemon_track_ambiguous_prefers_watchdog(mdb):
    song = playback_svc.match_daemon_track(mdb, 1, "Testlied", "Künstler", watchdog_track_id="t2")
    assert song.spotify_track_id == "t2"


def test_match_daemon_track_ambiguous_without_watchdog_takes_lowest_position(mdb):
    song = playback_svc.match_daemon_track(mdb, 1, "Testlied", "Künstler", watchdog_track_id="t3")
    assert song.spotify_track_id == "t1"  # lowest position_in_playlist


def test_match_daemon_track_no_match_returns_none(mdb):
    assert playback_svc.match_daemon_track(mdb, 1, "Unbekannt", "Niemand", None) is None
    _add_device(mdb, {"playback": {"playing": True, "title": "Unbekannt", "artist": "Niemand", "position_ms": 10}}, age_sec=0)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "daemon"
    assert state["track_id"] is None
    assert state["title"] == "Unbekannt"


# --- PLA-023: keep-last-known + 422 ---


def test_heartbeat_light_beat_keeps_last_known_heavy_fields(client, mdb):
    mdb.add(PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), created_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()
    heavy = {"spotify_process_status": "running", "playback": {"playing": True, "title": "T", "artist": "A", "position_ms": 1},
             "audio_devices": [{"id": "d1", "name": "Spk", "is_default": True}], "default_device": "d1", "listener_address": "10.0.0.1:9753"}
    assert client.post("/api/device/heartbeat", json=heavy, headers={"X-Device-Token": "tok"}).status_code == 200
    light = {"spotify_process_status": "running", "playback": {"playing": False, "title": "T", "artist": "A", "position_ms": 2}}
    r = client.post("/api/device/heartbeat", json=light, headers={"X-Device-Token": "tok"})
    assert r.status_code == 200  # keep-last-known: merged report still has audio_devices
    dev = mdb.execute(select(PlaybackDevice)).scalars().first()
    report = json.loads(dev.last_report_json)
    assert report["audio_devices"] == [{"id": "d1", "name": "Spk", "is_default": True}]  # unchanged
    assert report["playback"]["position_ms"] == 2  # light fields updated
    assert dev.listener_address == "10.0.0.1:9753"  # unchanged


def test_heartbeat_without_playback_rejected_422(client, mdb):
    mdb.add(PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), created_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()
    r = client.post("/api/device/heartbeat", json={"spotify_process_status": "running"}, headers={"X-Device-Token": "tok"})
    assert r.status_code == 422


# --- PLA-025 + PLA-041: public status payload, DB-only (no Spotify calls) ---


def test_public_status_uses_fresh_daemon_and_has_new_fields(client, mdb, monkeypatch):
    _watchdog(mdb)
    _add_device(mdb, {"playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 42000}}, age_sec=1)

    calls = []

    def _spy(self, *a, **kw):
        calls.append(a)
        raise AssertionError("Spotify API must not be called on the public status path")

    from app.spotify import client as spotify_client_mod

    for name in ("get_track", "get_playback_state", "refresh_token", "get_playlist_items", "search"):
        monkeypatch.setattr(spotify_client_mod.SpotifyClient, name, _spy, raising=False)

    r = client.get("/api/public/status")
    assert r.status_code == 200
    assert calls == []  # PLA-025/PLA-041: zero Spotify API calls
    cur = r.json()["current"]
    assert cur["title"] == "Testlied" and cur["artist"] == "Künstler"
    assert cur["position_ms"] == 42000 and cur["progress_ms"] == 42000  # progress_ms kept identical
    assert cur["is_playing"] is True and cur["paused"] is False
    assert cur["source"] == "daemon" and cur["track_id"] == "t1"
    assert cur["observed_at"] is not None
    assert cur["duration_ms"] == 200000
    assert cur["cover_url"] == "http://img/1"
    assert r.json()["current_track_id"] == "t1"


def test_public_status_paused_via_watchdog_shows_track(client, mdb, monkeypatch):
    _watchdog(mdb, playing=False, paused=True, current_track="t1", progress_ms=65000)

    from app.spotify import client as spotify_client_mod

    monkeypatch.setattr(spotify_client_mod.SpotifyClient, "get_track", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no API")), raising=False)
    r = client.get("/api/public/status")
    cur = r.json()["current"]
    assert cur["title"] == "Testlied"
    assert cur["is_playing"] is False and cur["paused"] is True
    assert cur["position_ms"] == 65000 and cur["source"] == "web_api"


def test_public_status_no_spotify_calls_even_with_missing_cover(client, mdb, monkeypatch):
    # track only known via TrackCache without cover -> must stay empty, no API call (PLA-041)
    mdb.add(TrackCache(spotify_track_id="tx", title="Nur Cache", artist="C", duration_ms=1000, cover_url=None, fetched_at=to_iso(datetime.now(timezone.utc))))
    _watchdog(mdb, playing=True, current_track="tx", progress_ms=10)
    mdb.commit()

    calls = []

    def _spy(self, *a, **kw):
        calls.append(a)
        raise AssertionError("Spotify API must not be called")

    from app.spotify import client as spotify_client_mod

    monkeypatch.setattr(spotify_client_mod.SpotifyClient, "get_track", _spy, raising=False)
    r = client.get("/api/public/status")
    assert r.status_code == 200
    assert calls == []
    cur = r.json()["current"]
    assert cur["cover_url"] is None
    assert cur["title"] == "Nur Cache"


# --- MOD-378: manual_queue requires at least one Song row in the event queue ---


def test_queue_state_manual_queue_with_non_empty_queue(mdb):
    # non-empty queue + track not in the table + context == playlist URI -> manual_queue
    state = {"title": "Fremd", "artist": "Jemand", "track_id": "tX"}
    watchdog = {"current_track": "tX", "context_uri": "spotify:playlist:pl1"}
    assert playback_svc.compute_queue_state(mdb, state, watchdog) == "manual_queue"


def test_queue_state_empty_queue_with_playlist_context_is_unknown(mdb):
    # MOD-378: empty Song table + context == playlist URI -> unknown (not manual_queue)
    from sqlalchemy import delete

    mdb.execute(delete(Song))
    mdb.commit()
    state = {"title": "Fremd", "artist": "Jemand", "track_id": "tX"}
    watchdog = {"current_track": "tX", "context_uri": "spotify:playlist:pl1"}
    assert playback_svc.compute_queue_state(mdb, state, watchdog) == "unknown"


def test_queue_state_ok_via_watchdog_current_track_in_non_empty_queue(mdb):
    # watchdog.current_track in a non-empty queue -> ok even when title/artist match nothing
    state = {"title": "Fremd", "artist": "Jemand", "track_id": None}
    watchdog = {"current_track": "t2", "context_uri": "spotify:playlist:pl1"}
    assert playback_svc.compute_queue_state(mdb, state, watchdog) == "ok"


# --- MOD-383 (T1): DB-only display fallback on the public status ---


def test_public_status_display_fallback_for_id_titled_rows(client, mdb, monkeypatch):
    now = datetime.now(timezone.utc)
    # broken row: title == track id, empty artist, duration 0; the cache has the metadata
    mdb.add(Song(event_id=1, spotify_track_id="t4", title="t4", artist="", duration_ms=0, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=4))
    mdb.add(TrackCache(spotify_track_id="t4", title="CacheTitel", artist="CacheBand", duration_ms=123000, cover_url="http://img/t4", fetched_at=to_iso(now)))
    # lonely row: no cache at all -> the raw id stays as last-resort title
    mdb.add(Song(event_id=1, spotify_track_id="t5", title="t5", artist="", duration_ms=0, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=5))
    mdb.commit()
    _watchdog(mdb, playing=True, current_track="t1", progress_ms=10)

    from app.spotify import client as spotify_client_mod

    monkeypatch.setattr(spotify_client_mod.SpotifyClient, "get_track", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no API")), raising=False)
    r = client.get("/api/public/status")
    assert r.status_code == 200
    q = {item["spotify_track_id"]: item for item in r.json()["queue"]}
    assert q["t1"]["title"] == "Testlied" and q["t1"]["artist"] == "Künstler"  # normal row unchanged
    assert q["t4"]["title"] == "CacheTitel" and q["t4"]["artist"] == "CacheBand"
    assert q["t4"]["duration_ms"] == 123000 and q["t4"]["cover_url"] == "http://img/t4"
    assert q["t5"]["title"] == "t5" and q["t5"]["artist"] == ""


# --- MOD-385 (T3): song_id for current + queue (queue highlight via internal id) ---


def _songs_by_track(mdb):
    return {s.spotify_track_id: s for s in mdb.execute(select(Song)).scalars().all()}


def test_public_status_exposes_song_id_web_api_source(client, mdb):
    _watchdog(mdb, playing=True, current_track="t3", progress_ms=100)
    r = client.get("/api/public/status")
    assert r.status_code == 200
    body = r.json()
    songs = _songs_by_track(mdb)
    assert body["current"]["source"] == "web_api"
    assert body["current"]["song_id"] == songs["t3"].id
    assert body["current_track_id"] == "t3"  # kept for compatibility
    q = {item["spotify_track_id"]: item for item in body["queue"]}
    assert q["t1"]["song_id"] == songs["t1"].id
    assert q["t2"]["song_id"] == songs["t2"].id
    assert q["t3"]["song_id"] == songs["t3"].id


def test_public_status_exposes_song_id_daemon_source(client, mdb):
    # ambiguous daemon title/artist, watchdog current_track t2 disambiguates the match
    _watchdog(mdb, playing=True, current_track="t2", progress_ms=100)
    _add_device(mdb, {"playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 42000}}, age_sec=1)
    r = client.get("/api/public/status")
    songs = _songs_by_track(mdb)
    assert r.json()["current"]["source"] == "daemon"
    assert r.json()["current"]["song_id"] == songs["t2"].id


def test_public_status_current_song_id_none_when_not_in_queue(client, mdb):
    now = datetime.now(timezone.utc)
    mdb.add(TrackCache(spotify_track_id="tx", title="Nur Cache", artist="C", duration_ms=1000, cover_url=None, fetched_at=to_iso(now)))
    mdb.commit()
    _watchdog(mdb, playing=True, current_track="tx", progress_ms=10)
    r = client.get("/api/public/status")
    cur = r.json()["current"]
    assert cur["title"] == "Nur Cache"
    assert cur["song_id"] is None  # cache-only track: no queue highlight


# --- C1: daemon-primary play counting on the heartbeat path (web_api stays fallback) ---


def _beat(client, playback, with_heavy=True):
    payload = {"spotify_process_status": "running", "playback": playback}
    if with_heavy:
        payload["audio_devices"] = [{"id": "d1", "name": "Spk", "is_default": True}]
        payload["default_device"] = "d1"
        payload["listener_address"] = "10.0.0.1:9753"
    return client.post("/api/device/heartbeat", json=payload, headers={"X-Device-Token": "tok"})


def _play_rows(mdb):
    return mdb.execute(select(PlayHistory)).scalars().all()


def test_c1_heartbeat_song_change_records_daemon_play(client, mdb):
    """(a)+(d): a fresh heartbeat with playing=true and a song change writes a
    PlayHistory row with observed_via="daemon" - server-side, without any frontend
    request (only the heartbeat POST itself happened)."""
    mdb.add(PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), created_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()
    r = _beat(client, {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 100})
    assert r.status_code == 200
    rows = _play_rows(mdb)
    assert len(rows) == 1
    assert rows[0].observed_via == "daemon"
    assert rows[0].spotify_track_id == "t1"  # ambiguous title -> lowest position
    # song change to a different track -> second row, still daemon
    r = _beat(client, {"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 5}, with_heavy=False)
    assert r.status_code == 200
    rows = _play_rows(mdb)
    assert len(rows) == 2
    assert rows[-1].observed_via == "daemon" and rows[-1].spotify_track_id == "t3"


def test_c1_heartbeat_paused_or_unknown_song_not_counted(client, mdb):
    mdb.add(PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), created_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()
    # paused with a title change -> no play row
    r = _beat(client, {"playing": False, "title": "Testlied", "artist": "Künstler", "position_ms": 100})
    assert r.status_code == 200
    assert _play_rows(mdb) == []
    # playing but no song of the active event matches -> no play row
    r = _beat(client, {"playing": True, "title": "Unbekannt", "artist": "Niemand", "position_ms": 5}, with_heavy=False)
    assert r.status_code == 200
    assert _play_rows(mdb) == []


class _WatchdogClient:
    """Minimal fake playback client for watchdog_tick (S-03: no real Spotify call)."""

    def __init__(self, state):
        self.state = state

    async def get_playback_state(self, token):
        return self.state

    async def set_shuffle(self, token, state, device_id=None):
        return None

    async def get_playlist(self, playlist_id, token):
        return {"snapshot_id": "s", "items": {"total": 1}, "name": "n", "public": True}

    async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "next": None}


def _accounts(mdb):
    now = datetime.now(timezone.utc)
    future = to_iso(now + timedelta(hours=1))
    mdb.add(SpotifyAccount(account="playback", access_token="tok-pb", refresh_token="rt", expires_at=future, authorized_at=now, scopes="x"))
    mdb.add(SpotifyAccount(account="admin", access_token="tok-admin", refresh_token="rt", expires_at=future, authorized_at=now, scopes="x"))
    mdb.commit()


def _web_state(track_id, playing=True):
    return {
        "is_playing": playing,
        "shuffle_state": False,
        "repeat_state": "off",
        "device": {"id": "d1"},
        "context": {"uri": "spotify:playlist:pl1"},
        "item": {"id": track_id},
        "progress_ms": 10,
    }


def test_c1_web_api_fallback_still_counts(client, mdb):
    """(b): the watchdog web_api path keeps counting playback starts."""
    import asyncio

    from app.scheduler import jobs

    _accounts(mdb)
    _run = asyncio.run
    _run(jobs.watchdog_tick(mdb, _WatchdogClient(_web_state("t3")), now=datetime.now(timezone.utc)))
    rows = _play_rows(mdb)
    assert len(rows) == 1
    assert rows[0].observed_via == "web_api" and rows[0].spotify_track_id == "t3"


def test_c1_no_double_count_when_both_channels_see_same_start(client, mdb):
    """(c): daemon heartbeat records the start; the web_api watchdog tick seeing the
    same track afterwards must not add a second row (marker last_play_start_{event_id})."""
    import asyncio

    from app.scheduler import jobs

    _accounts(mdb)
    mdb.add(PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), created_at=to_iso(datetime.now(timezone.utc))))
    mdb.commit()
    r = _beat(client, {"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 100})
    assert r.status_code == 200
    assert len(_play_rows(mdb)) == 1  # daemon row
    asyncio.run(jobs.watchdog_tick(mdb, _WatchdogClient(_web_state("t3")), now=datetime.now(timezone.utc)))
    rows = _play_rows(mdb)
    assert len(rows) == 1, f"double count: {[(r.spotify_track_id, r.observed_via) for r in rows]}"
    assert rows[0].observed_via == "daemon"


# --- D-449: cover fallback from the watchdog playback payload ---


def test_d449_webapi_cover_fallback_from_watchdog_payload(mdb):
    # no TrackCache row for t3 -> covers come from the watchdog snapshot (D-449)
    _watchdog(mdb, current_track="t3", playing=True, current_cover_url="http://img/wd64", current_cover_url_300="http://img/wd300")
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "web_api"
    assert state["track_id"] == "t3"
    assert state["cover_url"] == "http://img/wd64"
    assert state["cover_url_300"] == "http://img/wd300"


def test_d449_db_cover_wins_over_watchdog_payload(mdb):
    # t1 has a TrackCache cover -> the DB value wins, the watchdog payload only fills gaps
    _watchdog(mdb, current_track="t1", playing=True, current_cover_url="http://img/wd64", current_cover_url_300="http://img/wd300")
    state = playback_svc.build_current_playback_state(mdb)
    assert state["cover_url"] == "http://img/1"  # from TrackCache, not the watchdog payload
    assert state["cover_url_300"] == "http://img/wd300"  # cache has no 300px -> filled from the payload


def test_d449_daemon_source_cover_fallback_same_track(mdb):
    # fresh daemon report for t3 (no cache row); the watchdog snapshot covers the same track
    _watchdog(mdb, current_track="t3", current_cover_url="http://img/wd64", current_cover_url_300="http://img/wd300")
    _add_device(mdb, {"playback": {"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 5}}, age_sec=1)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "daemon"
    assert state["track_id"] == "t3"
    assert state["cover_url"] == "http://img/wd64"
    assert state["cover_url_300"] == "http://img/wd300"


def test_d449_daemon_source_ignores_watchdog_cover_of_other_track(mdb):
    # daemon plays t3 while the watchdog snapshot is about t1 -> no fallback (different track)
    _watchdog(mdb, current_track="t1", current_cover_url="http://img/wd64", current_cover_url_300="http://img/wd300")
    _add_device(mdb, {"playback": {"playing": True, "title": "Anderer", "artist": "Andere", "position_ms": 5}}, age_sec=1)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "daemon"
    assert state["track_id"] == "t3"
    assert state["cover_url"] is None
    assert state["cover_url_300"] is None


# --- D-466: DB -> watchdog snapshot -> daemon fallback chain for the current track ---


def test_d466_db_full_artist_chain_wins_over_daemon_first_artist(mdb):
    # the Song row carries the full artist chain; the daemon report only the first artist
    song = mdb.execute(select(Song).where(Song.spotify_track_id == "t1")).scalar_one()
    song.artist = "Künstler, Zweiter Künstler"
    mdb.commit()
    _watchdog(mdb, current_track="t1")
    _add_device(mdb, {"playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 5000}}, age_sec=1)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "daemon"
    assert state["song_id"] == song.id
    assert state["title"] == "Testlied"
    assert state["artist"] == "Künstler, Zweiter Künstler"  # full chain from the DB, not the daemon's first artist
    assert state["duration_ms"] == 200000  # Song row wins


def test_d466_watchdog_snapshot_completes_daemon_fields_without_db_match(mdb):
    # no Song/TrackCache row for the daemon track: the fresh watchdog snapshot of the same
    # track (full artist chain) completes the daemon's incomplete fields
    _watchdog(
        mdb,
        current_track="t9",
        current_title="Neuer Song",
        current_artist="Erster, Zweiter",
        progress_ms=1000,
    )
    _add_device(mdb, {"playback": {"playing": True, "title": "Neuer Song", "artist": "Erster", "position_ms": 1000}}, age_sec=1)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "daemon"
    assert state["track_id"] == "t9"  # adopted from the fresh snapshot (daemon artist is the first of the chain)
    assert state["title"] == "Neuer Song"
    assert state["artist"] == "Erster, Zweiter"  # watchdog full chain beats the daemon's first artist
    assert state["song_id"] is None


def test_d466_stale_watchdog_snapshot_does_not_complete_daemon_fields(mdb):
    # D-479 (aendert D-466): the track-id adoption no longer needs a fresh snapshot when
    # title/artist match, but the field completion (full artist chain) still does - so a
    # stale snapshot still must not overwrite the daemon's fields
    _watchdog(
        mdb,
        ts=to_iso(datetime.now(timezone.utc) - timedelta(hours=2)),
        current_track="t9",
        current_title="Neuer Song",
        current_artist="Erster, Zweiter",
        progress_ms=1000,
    )
    _add_device(mdb, {"playback": {"playing": True, "title": "Neuer Song", "artist": "Erster", "position_ms": 1000}}, age_sec=1)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "daemon"
    assert state["track_id"] == "t9"  # adopted beyond the freshness window (D-479, title/artist match)
    assert state["artist"] == "Erster"  # daemon value stays (field completion still gated on wd_fresh)


# --- D-479: cover of an unknown track persists beyond the watchdog freshness window ---


def test_d479_unknown_track_cover_stable_beyond_freshness_window(mdb):
    # daemon plays a track outside the event queue; the watchdog snapshot (hours old, the
    # watchdog only ticks every 60 s) carries the same normalized title/artist plus covers,
    # and the TrackCache row (filled by the watchdog get_track fallback) has the cover
    now = datetime.now(timezone.utc)
    stale = to_iso(now - timedelta(hours=1))
    mdb.add(TrackCache(spotify_track_id="ux", title="Manueller Song", artist="Fremd", duration_ms=123000,
                       cover_url="http://img/u64", cover_url_300="http://img/u300", fetched_at=stale))
    _watchdog(
        mdb,
        ts=stale,
        current_track="ux",
        current_title="Manueller Song",
        current_artist="Fremd",
        current_cover_url="http://img/wd64",
        current_cover_url_300="http://img/wd300",
        progress_ms=1000,
    )
    _add_device(mdb, {"playback": {"playing": True, "title": "Manueller Song", "artist": "Fremd", "position_ms": 5000}}, age_sec=1)
    for _ in range(3):  # repeated reads (reload simulation) stay stable across watchdog intervals
        state = playback_svc.build_current_playback_state(mdb, now=now)
        assert state["source"] == "daemon"
        assert state["track_id"] == "ux"
        assert state["song_id"] is None  # no queue highlight (MOD-385)
        assert state["cover_url"] == "http://img/u64"  # TrackCache cover wins (D-449)
        assert state["cover_url_300"] == "http://img/u300"
        assert state["duration_ms"] == 123000


def test_d479_unknown_track_resolved_via_trackcache_when_snapshot_differs(mdb):
    # the watchdog snapshot still shows the previous track - the TrackCache title/artist
    # match resolves identity and cover of the unknown daemon track anyway (DB-only)
    now = datetime.now(timezone.utc)
    mdb.add(TrackCache(spotify_track_id="ux", title="Manueller Song", artist="Fremd", duration_ms=123000,
                       cover_url="http://img/u64", cover_url_300="http://img/u300", fetched_at=to_iso(now)))
    _watchdog(mdb, current_track="t3", current_title="Anderer", current_artist="Andere", progress_ms=1000)
    _add_device(mdb, {"playback": {"playing": True, "title": "Manueller Song", "artist": "Fremd", "position_ms": 5000}}, age_sec=1)
    state = playback_svc.build_current_playback_state(mdb, now=now)
    assert state["source"] == "daemon"
    assert state["track_id"] == "ux"
    assert state["song_id"] is None
    assert state["cover_url"] == "http://img/u64"
    assert state["cover_url_300"] == "http://img/u300"
    assert state["duration_ms"] == 123000


def test_d479_unknown_track_without_any_db_row_has_no_cover_but_no_highlight(mdb):
    # nothing known about the track at all: no cover, but also no queue highlight and no crash
    _watchdog(mdb, current_track="t3", current_title="Anderer", current_artist="Andere", progress_ms=1000)
    _add_device(mdb, {"playback": {"playing": True, "title": "Völlig neu", "artist": "Niemand", "position_ms": 5000, "duration_ms": 99000}}, age_sec=1)
    state = playback_svc.build_current_playback_state(mdb)
    assert state["source"] == "daemon"
    assert state["track_id"] is None
    assert state["song_id"] is None
    assert state["cover_url"] is None
    assert state["duration_ms"] == 99000  # daemon report fallback for the duration
