"""D-101 (T1): event-driven playlist sync.

The watchdog tick makes zero playlists-family calls in steady state; every
trigger (initial fill, pending flag after a write, desync A, desync B, manual
endpoint) is proven, and the non-trigger cases are proven excluded.

Spotify is never called: fake clients / the httpx mock (S-03).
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

from app.models import AppSetting, EventConfig, PlayHistory, PlaybackDevice, Song, SpotifyAccount  # noqa: E402
from app.scheduler import jobs  # noqa: E402
from app.services.playlist import (  # noqa: E402
    _clear_sync_pending,
    _get_playlist_meta,
    _get_stored_snapshot,
    _get_sync_pending,
    _set_sync_pending,
    add_song,
    remove_song_async,
    reorder_song,
    sync_event_playlist,
)
from app.timeutil import to_iso  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def _item(tid, name=None):
    return {"item": {"id": tid, "type": "track", "name": name or f"Song {tid}",
                     "artists": [{"name": "K\u00fcnstler"}], "duration_ms": 1000,
                     "album": {"images": [{"url": f"http://img/{tid}"}]}}}


def _add_song_row(db, event, tid, position):
    song = Song(event_id=event.id, spotify_track_id=tid, title=f"Song {tid}", artist="A",
                duration_ms=1000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                position_in_playlist=position)
    db.add(song)
    db.commit()
    return song


def _accounts(db):
    now = datetime.now(timezone.utc)
    future = to_iso(now + timedelta(hours=1))
    db.add(SpotifyAccount(account="playback", access_token="tok-pb", refresh_token="rt", expires_at=future, authorized_at=now, scopes="x"))
    db.add(SpotifyAccount(account="admin", access_token="tok-admin", refresh_token="rt", expires_at=future, authorized_at=now, scopes="x"))
    db.commit()


def _state(event, track_id, *, playing=True, playlist_context=True, shuffle=False):
    return {
        "is_playing": playing,
        "shuffle_state": shuffle,
        "repeat_state": "off",
        "device": {"id": "d1", "name": "G", "volume_percent": 50},
        "context": {"uri": f"spotify:playlist:{event.active_playlist_id}" if playlist_context else "spotify:playlist:other"},
        "item": {"id": track_id} if track_id else None,
        "progress_ms": 10,
    }


class TickClient:
    """Counts playlists-family calls; serves a fixed item page."""

    def __init__(self, items=None, snapshot="snap-tick"):
        self.items = list(items or [])
        self.snapshot = snapshot
        self.playlist_calls = 0
        self.items_calls = 0
        self.state = None

    async def get_playback_state(self, token):
        return self.state

    async def get_playlist(self, playlist_id, token):
        self.playlist_calls += 1
        return {"id": playlist_id, "name": "LAN Playlist", "public": True,
                "snapshot_id": self.snapshot, "items": {"total": len(self.items)}}

    async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
        self.items_calls += 1
        page = self.items[offset:offset + limit]
        nxt = offset + limit < len(self.items)
        return {"items": page, "total": len(self.items), "limit": limit, "offset": offset, "next": "x" if nxt else None}


def _tick(db, event, client, now=None):
    client.state = getattr(client, "state", None)
    return _run(jobs.watchdog_tick(db, client, now=now or datetime.now(timezone.utc)))


# --- steady state: zero playlists-family calls ---


def test_steady_state_tick_makes_zero_playlists_calls(db, event):
    # steady state while playing: every song already has a PlayHistory row, so the
    # fallback "lowest position when all are played" applies and the playing track
    # (position 1) matches it -> no desync, zero playlists-family calls
    _accounts(db)
    s1 = _add_song_row(db, event, "t1", 1)
    s2 = _add_song_row(db, event, "t2", 2)
    _seed_played(db, event, s2)
    client = TickClient(items=[_item("t1"), _item("t2")])
    client.state = _state(event, "t1", playing=True, shuffle=False)
    result = _tick(db, event, client)
    assert client.playlist_calls == 0 and client.items_calls == 0
    # D-101: shuffle/repeat ride on the existing player call and land in watchdog_last
    assert result["shuffle_state"] is False and result["repeat_state"] == "off"
    stored = json.loads(db.get(AppSetting, "watchdog_last").value)
    assert stored["shuffle_state"] is False and stored["repeat_state"] == "off"


def test_paused_tick_without_flag_makes_zero_playlists_calls(db, event):
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    client = TickClient(items=[_item("t1")])
    client.state = _state(event, "t1", playing=False)
    _tick(db, event, client)
    assert client.playlist_calls == 0 and client.items_calls == 0


# --- every write action sets the pending flag; next tick = exactly one reconcile ---


class WriteClient(TickClient):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.add_calls = 0
        self.remove_calls = 0
        self.reorder_calls = 0

    async def get_track(self, track_id, token):
        return {"id": track_id, "name": "Neu", "artists": [{"name": "Band"}], "duration_ms": 2000, "album": {"images": []}}

    async def add_items(self, playlist_id, uris, token, position=None):
        self.add_calls += 1
        self.snapshot = f"snap-add-{self.add_calls}"
        return {"snapshot_id": self.snapshot}

    async def remove_items(self, playlist_id, uris, snapshot_id, token):
        self.remove_calls += 1
        self.snapshot = f"snap-del-{self.remove_calls}"
        return {"snapshot_id": self.snapshot}

    async def reorder_items(self, playlist_id, range_start, insert_before, token, snapshot_id=None):
        self.reorder_calls += 1
        self.snapshot = f"snap-re-{self.reorder_calls}"
        return {"snapshot_id": self.snapshot}


def test_write_actions_set_pending_flag(db, event, user):
    config = db.get(EventConfig, event.id)
    client = WriteClient()
    song_a = _add_song_row(db, event, "a" * 22, 1)
    song_b = _add_song_row(db, event, "b" * 22, 2)
    db.commit()

    _run(add_song(db, client, event, config, "c" * 22, "tok-admin", user=None))
    assert _get_sync_pending(db, event.id) is True
    _clear_sync_pending(db, event.id)
    db.commit()

    _run(remove_song_async(db, client, event, song_b, "tok-admin", actor=user))
    assert _get_sync_pending(db, event.id) is True
    _clear_sync_pending(db, event.id)
    db.commit()

    _run(reorder_song(db, client, event, song_a, 2, "tok-admin", actor=user))
    assert _get_sync_pending(db, event.id) is True


def test_pending_flag_reconciles_exactly_once_then_cleared(db, event):
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    _add_song_row(db, event, "t2", 2)
    _set_sync_pending(db, event.id)
    db.commit()
    client = TickClient(items=[_item("t1"), _item("t2")])
    client.state = _state(event, "t1", playing=False)  # paused: no desync heuristics
    _tick(db, event, client)
    assert client.playlist_calls == 1  # exactly one reconcile
    assert client.items_calls >= 1
    assert _get_sync_pending(db, event.id) is False  # flag cleared
    assert _get_stored_snapshot(db, event.id) == "snap-tick"
    assert _get_playlist_meta(db, event.id) == {"name": "LAN Playlist", "public": True, "total_tracks": 2}
    # next tick: steady state again, zero playlists calls
    client.playlist_calls = 0
    client.items_calls = 0
    _tick(db, event, client)
    assert client.playlist_calls == 0 and client.items_calls == 0


def test_multiple_actions_coalesce_into_one_sync(db, event):
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    _set_sync_pending(db, event.id)
    _set_sync_pending(db, event.id)  # second action before the tick: same flag
    db.commit()
    client = TickClient(items=[_item("t1")])
    client.state = _state(event, "t1", playing=False)
    _tick(db, event, client)
    assert client.playlist_calls == 1
    assert client.items_calls == 1


# --- initial sync (no Song rows) ---


def test_initial_sync_when_event_has_no_songs(db, event):
    _accounts(db)
    client = TickClient(items=[_item("t1"), _item("t2")])
    client.state = _state(event, "t1", playing=False)
    _tick(db, event, client)
    assert client.playlist_calls == 1 and client.items_calls >= 1
    songs = db.execute(select(Song).where(Song.event_id == event.id)).scalars().all()
    assert len(songs) == 2  # initial fill happened


def test_initial_sync_runs_exactly_once_for_empty_playlist(db, event):
    """Block 3: empty playlist + two watchdog ticks -> exactly one sync_event_playlist
    call and the initial_sync_done marker is set (no endless sync of an empty playlist)."""
    from app.services.playlist import _get_initial_sync_done

    _accounts(db)
    client = TickClient(items=[])  # Spotify playlist is empty
    client.state = _state(event, None, playing=False)
    _tick(db, event, client)
    assert client.playlist_calls == 1 and client.items_calls == 1  # one initial sync
    assert _get_initial_sync_done(db, event.id) is True  # marker set even though playlist stayed empty
    _tick(db, event, client)  # second tick: no further sync
    assert client.playlist_calls == 1 and client.items_calls == 1


# --- desync A: playing track unknown to the event, context = event playlist ---


def test_desync_a_triggers_exactly_one_reconcile(db, event):
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    client = TickClient(items=[_item("t1")])
    client.state = _state(event, "unknown-track", playing=True, playlist_context=True)
    _tick(db, event, client)
    assert client.playlist_calls == 1 and client.items_calls >= 1


def test_desync_a_not_fired_for_foreign_context(db, event):
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    client = TickClient(items=[_item("t1")])
    client.state = _state(event, "unknown-track", playing=True, playlist_context=False)
    _tick(db, event, client)
    assert client.playlist_calls == 0 and client.items_calls == 0


def test_desync_a_not_fired_when_track_is_known(db, event):
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    client = TickClient(items=[_item("t1")])
    client.state = _state(event, "t1", playing=False)
    _tick(db, event, client)
    assert client.playlist_calls == 0


# --- desync B: order violation, hourly cap, shuffle guard ---


def _seed_played(db, event, song):
    db.add(PlayHistory(event_id=event.id, song_id=song.id, spotify_track_id=song.spotify_track_id, started_at=to_iso(datetime.now(timezone.utc)), observed_via="web_api"))
    db.commit()


def test_desync_b_triggers_once_then_hourly_cap_blocks(db, event):
    # D-468: desync B fires on the observed track change (no debounce marker anymore);
    # the auto-sync still runs at most once per hour per event
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    _add_song_row(db, event, "t2", 2)
    _add_song_row(db, event, "t3", 3)
    jobs._desync_b_reset(event.id)
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    now = datetime.now(timezone.utc)
    client.state = _state(event, "t1", playing=True, shuffle=False)
    r = _tick(db, event, client, now=now)  # first tick only sets the expectation (t2)
    assert client.playlist_calls == 0
    assert not [w for w in r["warnings"] if w["code"] == "playlist_desync_b"]
    client.state = _state(event, "t3", playing=True, shuffle=False)  # deviation: expected t2
    r = _tick(db, event, client, now=now)
    assert client.playlist_calls == 1  # desync B fired on the track change
    assert any(w["code"] == "playlist_desync_b" for w in r["warnings"])
    assert db.get(AppSetting, f"last_desync_sync_{event.id}") is not None
    client.playlist_calls = 0
    client.items_calls = 0
    client.state = _state(event, "t1", playing=True, shuffle=False)  # t3 -> t1 is the wrap change
    r = _tick(db, event, client, now=now + timedelta(minutes=30))
    assert client.playlist_calls == 0  # expected change: no desync
    client.state = _state(event, "t3", playing=True, shuffle=False)  # t1 -> t3 deviates (expected t2)
    r = _tick(db, event, client, now=now + timedelta(minutes=30))  # inside the 1 h cap
    assert client.playlist_calls == 0 and client.items_calls == 0  # cap blocks the sync
    msgs = [w["message"] for w in r["warnings"] if w["code"] == "playlist_desync_b"]
    assert msgs and "nächster Auto-Sync voraussichtlich" in msgs[0], msgs  # D-459d outlook stays
    client.state = _state(event, "t1", playing=True, shuffle=False)  # t3 -> t1 wrap, expected
    _tick(db, event, client, now=now + timedelta(minutes=61))
    assert client.playlist_calls == 0
    client.state = _state(event, "t3", playing=True, shuffle=False)  # t1 -> t3 deviates again
    _tick(db, event, client, now=now + timedelta(minutes=61))  # cap expired -> fires again
    assert client.playlist_calls == 1


def test_desync_b_never_fires_while_shuffle_active(db, event):
    _accounts(db)
    s1 = _add_song_row(db, event, "t1", 1)
    _add_song_row(db, event, "t2", 2)
    _seed_played(db, event, s1)
    client = TickClient(items=[_item("t1"), _item("t2")])
    # Web API shuffle on
    client.state = _state(event, "t1", playing=True, shuffle=True)
    _tick(db, event, client)
    assert client.playlist_calls == 0
    # Web API shuffle off but fresh daemon report says shuffle on
    client.state = _state(event, "t1", playing=True, shuffle=False)
    now = datetime.now(timezone.utc)
    dev = PlaybackDevice(name="pc", device_token_hash="h", last_seen=to_iso(now),
                         spotify_process_status="running",
                         last_report_json=json.dumps({"playback": {"playing": True, "title": "Song t1", "artist": "A", "shuffle": True}}),
                         restart_on_exit=1, listener_address="10.0.0.9:9753", created_at=to_iso(now))
    db.add(dev)
    db.commit()
    _tick(db, event, client, now=now)
    assert client.playlist_calls == 0


def test_desync_b_not_fired_when_playing_track_is_lowest_unplayed(db, event):
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    s2 = _add_song_row(db, event, "t2", 2)
    _seed_played(db, event, s2)  # after this tick records t1, all are played -> fallback lowest = 1
    client = TickClient(items=[_item("t1"), _item("t2")])
    client.state = _state(event, "t1", playing=True, shuffle=False)  # playing pos 1 == fallback 1
    _tick(db, event, client)
    assert client.playlist_calls == 0


def test_desync_b_ignores_play_history_order_only_track_changes(db, event):
    # D-468 replaces the old "lowest unplayed position" heuristic: play history no longer
    # matters - playing pos 2 then pos 3 in queue order is NOT a desync even though
    # pos 1 was never played
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    _add_song_row(db, event, "t2", 2)
    _add_song_row(db, event, "t3", 3)
    jobs._desync_b_reset(event.id)
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    client.state = _state(event, "t2", playing=True, shuffle=False)  # expectation: t3
    r = _tick(db, event, client)
    assert client.playlist_calls == 0 and not [w for w in r["warnings"] if w["code"] == "playlist_desync_b"]
    client.state = _state(event, "t3", playing=True, shuffle=False)  # t2 -> t3: expected change
    r = _tick(db, event, client)
    assert client.playlist_calls == 0 and not [w for w in r["warnings"] if w["code"] == "playlist_desync_b"]


# --- manual sync endpoint + DB-only admin playlist GET (httpx-level mock) ---


def test_sync_event_playlist_stores_snapshot_and_meta(db, event):
    from tests.spotify_mock import SpotifyApiMock, playlist_item

    mock = SpotifyApiMock(playlist_items=[playlist_item("t1"), playlist_item("t2")])
    client = mock.make_client()
    result = _run(sync_event_playlist(db, client, event, "tok-admin"))
    assert result == {"synced": True, "added": 2, "removed": 0, "total": 2}
    assert _get_stored_snapshot(db, event.id) == "snap-1"
    assert _get_playlist_meta(db, event.id)["name"] == "LAN Playlist"
    assert _get_playlist_meta(db, event.id)["total_tracks"] == 2


# --- route level: POST /api/admin/playlist/sync + GET without Spotify call ---

import pathlib as _pl  # noqa: E402

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-event-sync.db"
for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-event-sync.db{_suffix}")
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
        p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-event-sync-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = _ce(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-event-sync-fixture.db", connect_args={"check_same_thread": False})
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


def test_manual_sync_endpoint_reconciles_immediately(api_client, api_db, monkeypatch):
    from tests.spotify_mock import SpotifyApiMock, playlist_item

    import app.routes.admin_playlist as admin_playlist_mod

    mock = SpotifyApiMock(playlist_id="playlist123", playlist_items=[playlist_item("t1"), playlist_item("t2")])
    monkeypatch.setattr(admin_playlist_mod, "SpotifyClient", lambda: mock.make_client())

    async def fake_token(db, account, client=None):
        return "tok-admin"

    monkeypatch.setattr(admin_playlist_mod, "get_valid_token", fake_token)
    _login_admin(api_client)
    r = api_client.post("/api/admin/playlist/sync", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["synced"] is True and body["added"] == 2 and body["removed"] == 0 and body["total"] == 2
    assert "GET /v1/playlists/playlist123" in mock.calls
    assert any("GET /v1/playlists/playlist123/items" in c for c in mock.calls)
    # snapshot + meta stored
    assert _get_stored_snapshot(api_db, 1) is not None
    meta = _get_playlist_meta(api_db, 1)
    assert meta["name"] == "LAN Playlist" and meta["total_tracks"] == 2


def test_admin_playlist_get_makes_no_spotify_call_and_serves_cached_meta(api_client, api_db, monkeypatch):
    import app.routes.admin_playlist as admin_playlist_mod
    from tests.spotify_mock import SpotifyApiMock, playlist_item

    mock = SpotifyApiMock(playlist_id="playlist123", playlist_items=[playlist_item("t1")])

    class BoomClient:
        def __init__(self, *a, **kw):
            raise AssertionError("GET /api/admin/playlist must not build a Spotify client (D-101)")

    monkeypatch.setattr(admin_playlist_mod, "SpotifyClient", BoomClient)
    _login_admin(api_client)
    # never synced -> meta null values
    r = api_client.get("/api/admin/playlist")
    assert r.status_code == 200
    body = r.json()
    assert body["playlist"] == {"name": None, "public": None, "total_tracks": None}
    assert body["songs"] == []
    assert mock.call_count == 0
    # after a sync the cached meta is served, still without any Spotify call
    api_db.add(AppSetting(key="playlist_meta_1", value=json.dumps({"name": "LAN Playlist", "public": True, "total_tracks": 7})))
    api_db.commit()
    r = api_client.get("/api/admin/playlist")
    assert r.status_code == 200
    assert r.json()["playlist"] == {"name": "LAN Playlist", "public": True, "total_tracks": 7}
    assert mock.call_count == 0


def test_manual_sync_endpoint_requires_playlist_sync(api_client, api_db, monkeypatch):
    """Block 4: POST /api/admin/playlist/sync needs the dedicated playlist.sync permission
    (a role with only playlist.view gets 403)."""  # a role with only playlist.view may read but not sync
    import json as _json2

    from app.models import Role, User

    api_db.add(Role(name="viewer", display_name="Viewer", permissions=_json2.dumps({"playlist.view": True}), is_default=0, is_admin_role=0))
    api_db.add(User(username="vic", role="viewer", password_hash=hash_password("vic-password-123"), login_disabled=0, created_at=to_iso(datetime.now(timezone.utc))))
    api_db.commit()
    r = api_client.post("/api/auth/login", json={"username": "vic", "password": "vic-password-123"})
    assert r.status_code == 200
    assert api_client.get("/api/admin/playlist").status_code == 200
    assert api_client.post("/api/admin/playlist/sync", json={}).status_code == 403


def test_manual_sync_endpoint_rate_limited_after_10_calls_per_hour(api_client, api_db, monkeypatch):
    """Block 4: sliding window 10 calls/hour/user - the 11th call inside the hour gets
    HTTP 429 with code sync_rate_limited and the remaining wait in seconds."""
    from tests.spotify_mock import SpotifyApiMock, playlist_item

    import app.routes.admin_playlist as admin_playlist_mod

    mock = SpotifyApiMock(playlist_id="playlist123", playlist_items=[playlist_item("t1")])
    monkeypatch.setattr(admin_playlist_mod, "SpotifyClient", lambda: mock.make_client())

    async def fake_token(db, account, client=None):
        return "tok-admin"

    monkeypatch.setattr(admin_playlist_mod, "get_valid_token", fake_token)
    admin_playlist_mod._reset_sync_rate_state()
    from app.spotify.throttle import family_limiter

    _login_admin(api_client)
    for i in range(10):
        family_limiter.reset()  # keep the mocked client usable across the 10 calls
        r = api_client.post("/api/admin/playlist/sync", json={})
        assert r.status_code == 200, f"call {i + 1}: {r.status_code} {r.text[:200]}"
    r = api_client.post("/api/admin/playlist/sync", json={})
    assert r.status_code == 429
    err = r.json()["error"]
    assert err["code"] == "sync_rate_limited"
    assert err["details"]["retry_after_sec"] >= 1  # remaining wait in seconds


def test_plays_per_song_counts_each_playback_start(db, event):
    """Block 7 acceptance: track changes A -> B -> A yield plays_per_song A:2, B:1;
    repeated ticks of the same track do not add rows (no more 1x-stuck counter)."""
    from app.routes.public import public_stats_charts
    from app.models import PlayHistory

    _accounts(db)
    _add_song_row(db, event, "tA", 1)
    _add_song_row(db, event, "tB", 2)
    client = TickClient(items=[_item("tA"), _item("tB")])
    client.state = _state(event, "tA", playing=True)
    _tick(db, event, client)
    _tick(db, event, client)  # same track again: still one start
    assert db.execute(select(PlayHistory)).scalars().all().__len__() == 1
    client.state = _state(event, "tB", playing=True)
    _tick(db, event, client)
    client.state = _state(event, "tA", playing=True)  # track change back to A: second start
    _tick(db, event, client)
    db.commit()
    # E2: only daemon-confirmed full plays count in plays_per_song - confirm one
    # second (song duration 1000 ms, threshold 0.98 -> 1 s is full) per play row
    from app.models import PlayConfirmedSecond

    for ph in db.execute(select(PlayHistory)).scalars().all():
        db.add(PlayConfirmedSecond(play_history_id=ph.id, second=0))
    db.commit()
    # D-457: charts read the persistent counters - rate the seeded rows via the
    # idempotent backfill (same rating logic as the record_daemon_play_seconds hook)
    from app.services.play_counters import backfill_play_counters

    backfill_play_counters(db)
    charts = public_stats_charts(db)
    plays = {p["title"]: p["plays"] for p in charts["plays_per_song"]}
    assert plays == {"Song tA": 2, "Song tB": 1}, plays
    partials = {p["title"]: p["plays"] for p in charts["partial_plays_per_song"]}
    assert partials == {"Song tA": 0, "Song tB": 0}, partials


def test_c2_plays_per_song_lists_every_song_with_zero_plays(db, event):
    """C2: no cap anymore - every song of the active event appears (0 plays included),
    sorted by plays descending, then playlist position ascending."""
    from app.routes.public import public_stats_charts

    sA = _add_song_row(db, event, "tA", 1)
    sB = _add_song_row(db, event, "tB", 2)
    sC = _add_song_row(db, event, "tC", 3)
    sD = _add_song_row(db, event, "tD", 4)
    now = to_iso(datetime.now(timezone.utc))
    ph_b = PlayHistory(event_id=event.id, song_id=sB.id, spotify_track_id="tB", started_at=now, observed_via="daemon")
    ph_d_web = PlayHistory(event_id=event.id, song_id=sD.id, spotify_track_id="tD", started_at=now, observed_via="web_api")
    ph_d = PlayHistory(event_id=event.id, song_id=sD.id, spotify_track_id="tD", started_at=now, observed_via="daemon")
    db.add_all([ph_b, ph_d_web, ph_d])
    db.commit()
    # E2: only daemon-confirmed seconds count - the web_api row stays unrated,
    # one confirmed second on a 1000 ms song is a full play (threshold 0.98)
    from app.models import PlayConfirmedSecond

    db.add(PlayConfirmedSecond(play_history_id=ph_b.id, second=0))
    db.add(PlayConfirmedSecond(play_history_id=ph_d.id, second=0))
    db.commit()
    # D-457: rate the seeded rows via the idempotent backfill (counters are the chart source)
    from app.services.play_counters import backfill_play_counters

    backfill_play_counters(db)
    charts = public_stats_charts(db)
    entries = charts["plays_per_song"]
    assert [e["title"] for e in entries] == ["Song tB", "Song tD", "Song tA", "Song tC"], entries
    assert [e["plays"] for e in entries] == [1, 1, 0, 0], entries
    # B1: every entry also carries the playlist position for the chart category labels
    assert [e["position"] for e in entries] == [2, 4, 1, 3], entries
    # E2: the unconfirmed web_api row is neither full nor partial
    partials = charts["partial_plays_per_song"]
    assert all(e["plays"] == 0 for e in partials), partials


# --- E7: desync A/B surface as watchdog warnings on the monitoring page ---


def test_e7_desync_a_warning_in_watchdog_result(db, event):
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    client = TickClient(items=[_item("t1")])
    client.state = _state(event, "unknown-track", playing=True, playlist_context=True)
    result = _tick(db, event, client)
    codes = [w["code"] for w in result["warnings"]]
    assert "playlist_desync_a" in codes, codes
    assert client.playlist_calls == 1  # auto-sync still runs


def test_e7_desync_b_warns_also_during_autosync_cooldown(db, event):
    # D-468: the warning fires on the deviating track change; during the 1 h cooldown it
    # carries the sync outlook and no second sync runs
    _accounts(db)
    _add_song_row(db, event, "t1", 1)
    _add_song_row(db, event, "t2", 2)
    _add_song_row(db, event, "t3", 3)
    jobs._desync_b_reset(event.id)
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    now = datetime.now(timezone.utc)
    client.state = _state(event, "t1", playing=True, shuffle=False)
    r0 = _tick(db, event, client, now=now)  # sets the expectation (t2), no change yet
    assert "playlist_desync_b" not in [w["code"] for w in r0["warnings"]]
    assert client.playlist_calls == 0
    client.state = _state(event, "t3", playing=True, shuffle=False)  # deviating change
    r1 = _tick(db, event, client, now=now)
    assert "playlist_desync_b" in [w["code"] for w in r1["warnings"]]
    assert client.playlist_calls == 1  # auto-sync ran
    client.state = _state(event, "t1", playing=True, shuffle=False)  # wrap t3 -> t1, expected
    r2 = _tick(db, event, client, now=now + timedelta(minutes=30))
    assert "playlist_desync_b" not in [w["code"] for w in r2["warnings"]]
    client.state = _state(event, "t3", playing=True, shuffle=False)  # t1 -> t3 deviates again
    r3 = _tick(db, event, client, now=now + timedelta(minutes=30))  # inside the 1 h cooldown
    assert "playlist_desync_b" in [w["code"] for w in r3["warnings"]]  # warning still present
    msg3 = [w["message"] for w in r3["warnings"] if w["code"] == "playlist_desync_b"][0]
    assert "nächster Auto-Sync voraussichtlich" in msg3, msg3  # D-459d: sync outlook in the warning
    assert client.playlist_calls == 1  # but no second sync during the cooldown



async def test_sync_event_playlist_holds_no_write_lock_during_item_pagination(file_db):
    """D-529: sync_event_playlist must not hold the SQLite write lock while it
    paginates the items - meta + snapshot are written in one short transaction only
    AFTER the pagination, so a parallel writer on another connection completes
    immediately while the sync is parked between pages."""
    import time

    from sqlalchemy import text

    from app.models import AppSetting
    from app.services.playlist import _get_playlist_meta, _get_stored_snapshot
    from tests.conftest import GatedPagesClient
    from tests.spotify_mock import playlist_item

    session, session_factory, event = file_db
    items = [playlist_item(f"t{i:03d}") for i in range(150)]  # 2 pages

    class _Client(GatedPagesClient):
        async def get_playlist(self, playlist_id, token):
            return {"snapshot_id": "snap-gated", "name": "LAN Playlist", "public": True,
                    "items": {"total": len(items), "limit": 100, "offset": 0, "next": "x"}}

    client = _Client(items, gate_after_call=2)
    errors: list[str] = []

    def parallel_writer():
        engine = session.get_bind()
        try:
            with engine.connect() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                conn.execute(text("INSERT INTO app_settings (key, value) VALUES ('probe_event', '1')"))
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
        s2 = session_factory()
        try:
            s2.add(AppSetting(key="probe_event_session", value="1"))
            s2.commit()
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
        finally:
            s2.close()

    sync_task = asyncio.create_task(sync_event_playlist(session, client, event, "tok-admin"))
    # bounded wait until parked on the gated items page (no fixed sleep)
    for _ in range(200):
        if client.calls >= 2:
            break
        await asyncio.sleep(0.01)
    assert client.calls == 2  # parked on the gated items page
    t0 = time.monotonic()
    await asyncio.to_thread(parallel_writer)
    elapsed = time.monotonic() - t0
    client.gate.set()
    result = await sync_task
    assert result["synced"] is True and result["total"] == 150
    assert not errors, errors
    assert elapsed < 1.0
    # snapshot + meta landed in the post-pagination short transaction
    assert _get_stored_snapshot(session, event.id) == "snap-gated"
    assert _get_playlist_meta(session, event.id)["total_tracks"] == 150
