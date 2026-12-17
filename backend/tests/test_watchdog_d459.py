"""D-459 tests: auto-sync gates (manual_queue/foreign_playlist), cover fallback via
one get_track + TrackCache upsert, daemon-path track-id adoption from a fresh
watchdog snapshot, desync-B expected-position exclusion + debounce reset on playlist
writes, desync warning texts with sync outlook, and the shuffle auto-disable gate.

Spotify is never called for real: fake clients only (S-03).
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

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-d459.db"

from app.models import AppSetting, PlayHistory, PlaybackDevice, Song, SpotifyAccount, TrackCache  # noqa: E402
from app.scheduler import jobs  # noqa: E402
from app.services.playback import build_current_playback_state  # noqa: E402
from app.services.playlist import _set_sync_pending  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def _accounts(db):
    now = datetime.now(timezone.utc)
    future = to_iso(now + timedelta(hours=1))
    db.add(SpotifyAccount(account="playback", access_token="tok-pb", refresh_token="rt", expires_at=future, authorized_at=now, scopes="x"))
    db.add(SpotifyAccount(account="admin", access_token="tok-admin", refresh_token="rt", expires_at=future, authorized_at=now, scopes="x"))
    db.commit()


def _song(db, event, tid, position, name=None, added_at=None):
    s = Song(event_id=event.id, spotify_track_id=tid, title=name or f"Song {tid}", artist="A",
             duration_ms=1000, added_by_user_id=None,
             added_at=added_at or to_iso(datetime.now(timezone.utc)), position_in_playlist=position)
    db.add(s)
    db.commit()
    return s


def _seed_played(db, event, song, started_at=None):
    db.add(PlayHistory(event_id=event.id, song_id=song.id, spotify_track_id=song.spotify_track_id,
                       started_at=started_at or to_iso(datetime.now(timezone.utc)), observed_via="web_api"))
    db.commit()


def _state(event, track_id, *, playing=True, name=None, artist="A", context_playlist=True, shuffle=False):
    return {
        "is_playing": playing,
        "shuffle_state": shuffle,
        "repeat_state": "off",
        "device": {"id": "d1", "name": "G", "volume_percent": 50},
        "context": {"uri": f"spotify:playlist:{event.active_playlist_id}" if context_playlist else "spotify:playlist:other"},
        "item": {"id": track_id, "name": name or f"Song {track_id}", "artists": [{"name": artist}], "duration_ms": 1000},
        "progress_ms": 10,
    }


class TickClient:
    def __init__(self, items=None):
        self.items = list(items or [])
        self.playlist_calls = 0
        self.items_calls = 0
        self.get_track_calls = []
        self.state = None

    async def get_playback_state(self, token):
        return self.state

    async def get_playlist(self, playlist_id, token):
        self.playlist_calls += 1
        return {"id": playlist_id, "name": "P", "public": True, "snapshot_id": "s", "items": {"total": len(self.items)}}

    async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
        self.items_calls += 1
        page = self.items[offset:offset + limit]
        return {"items": page, "total": len(self.items), "limit": limit, "offset": offset, "next": None}

    async def get_track(self, track_id, token):
        self.get_track_calls.append(track_id)
        return {"id": track_id, "name": "Manual Song", "artists": [{"name": "Manual Artist"}],
                "duration_ms": 42000, "album": {"images": [{"url": "http://img/big", "width": 640}, {"url": "http://img/300", "width": 300}, {"url": "http://img/64", "width": 64}]}}


def _item(tid):
    return {"item": {"id": tid, "type": "track", "name": f"Song {tid}", "artists": [{"name": "A"}], "duration_ms": 1000, "album": {"images": []}}}


def _tick(db, client, now=None):
    return _run(jobs.watchdog_tick(db, client, now=now or datetime.now(timezone.utc)))


# --- 5a: auto-sync gate - manual_queue suppresses desync A and B ---


def test_desync_a_suppressed_for_manual_queue(db, event):
    _accounts(db)
    _song(db, event, "t1", 1)
    client = TickClient(items=[_item("t1")])
    # unknown track, full item metadata that matches no song, context = event playlist
    # -> classification manual_queue -> no auto-sync, warning carries the reason
    client.state = _state(event, "manual1", name="Manueller Song", artist="Jemand")
    r = _tick(db, client)
    assert client.playlist_calls == 0 and client.items_calls == 0
    msgs = [w["message"] for w in r["warnings"] if w["code"] == "playlist_desync_a"]
    assert msgs and "Auto-Sync unterdrückt: manuelle Warteschlange erkannt" in msgs[0], msgs


def test_desync_b_gate_classification_helpers(db, event):
    # the D-459a gates (manual_queue / foreign_playlist) classify via the shared helper
    _accounts(db)
    _song(db, event, "t1", 1, name="Bekannt")
    from app.scheduler.jobs import _raw_queue_state

    wd = {"context_uri": f"spotify:playlist:{event.active_playlist_id}", "current_track": None}
    st = {"item": {"id": "zzz", "name": "Neu manuell", "artists": [{"name": "X"}]}}
    assert _raw_queue_state(db, st, wd) == "manual_queue"
    st_foreign = {"item": {"id": "zzz", "name": "Neu", "artists": [{"name": "X"}]}}
    wd_foreign = {"context_uri": "spotify:playlist:other", "current_track": None}
    assert _raw_queue_state(db, st_foreign, wd_foreign) == "foreign_playlist"


# --- D-468: desync B via expected-next-track (in-memory), replacing the position heuristic ---


def _three_songs(db, event):
    _accounts(db)
    _song(db, event, "t1", 1)
    _song(db, event, "t2", 2)
    _song(db, event, "t3", 3)
    jobs._desync_b_reset(event.id)


def _desync_b_warnings(result):
    return [w for w in result["warnings"] if w["code"] == "playlist_desync_b"]


def test_desync_b_expected_change_no_desync(db, event):
    _three_songs(db, event)
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    client.state = _state(event, "t1")
    r = _tick(db, client)  # first tick only sets the expectation (t2)
    assert _desync_b_warnings(r) == []
    client.state = _state(event, "t2")  # expected change t1 -> t2
    r = _tick(db, client)
    assert _desync_b_warnings(r) == [], _desync_b_warnings(r)
    assert client.playlist_calls == 0  # no auto-sync


def test_desync_b_deviating_change_warns_and_syncs(db, event):
    _three_songs(db, event)
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    client.state = _state(event, "t1")
    _tick(db, client)
    client.state = _state(event, "t3")  # deviation: expected t2, got t3
    r = _tick(db, client)
    msgs = [w["message"] for w in _desync_b_warnings(r)]
    assert msgs and "erwartet Position 2" in msgs[0] and "Auto-Sync läuft" in msgs[0], msgs
    assert client.playlist_calls == 1  # auto-sync ran (no cooldown yet)


def test_desync_b_wrap_last_to_first_no_desync(db, event):
    _three_songs(db, event)
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    client.state = _state(event, "t3")  # last position -> expected next is position 1 (t1)
    _tick(db, client)
    client.state = _state(event, "t1")  # wrap t3 -> t1 is the expected change
    r = _tick(db, client)
    assert _desync_b_warnings(r) == [], _desync_b_warnings(r)
    assert client.playlist_calls == 0


def test_desync_b_suspended_while_sync_pending(db, event):
    _three_songs(db, event)
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    client.state = _state(event, "t1")
    _tick(db, client)
    # a playlist write marks sync pending: recognition is suspended until the new
    # positions are transmitted
    _set_sync_pending(db, event.id)
    db.commit()
    client.state = _state(event, "t3")  # deviation, but suspended
    r = _tick(db, client)
    assert _desync_b_warnings(r) == [], _desync_b_warnings(r)
    assert client.playlist_calls == 1  # the pending sync itself ran once
    # expectation rebuilt from the (unchanged) positions: t3 -> expects t1
    client.state = _state(event, "t3")
    r = _tick(db, client)
    assert _desync_b_warnings(r) == []
    client.state = _state(event, "t1")  # t3 -> t1 matches the rebuilt expectation (wrap)
    r = _tick(db, client)
    assert _desync_b_warnings(r) == []


def test_desync_b_suspended_during_shuffle_pending(db, event, monkeypatch):
    _three_songs(db, event)
    from app.services import playlist as playlist_svc

    async def fake_resume(db_, client, event_, token):
        return True

    monkeypatch.setattr(playlist_svc, "resume_pending_shuffle", fake_resume)
    playlist_svc._set_shuffle_marker(db, event.id, {"uris": [], "done_chunks": 0})
    db.commit()
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    client.state = _state(event, "t1")
    _tick(db, client)  # shuffle marker set before -> suspended branch, no expectation
    client.state = _state(event, "t3")  # deviation while shuffle pending
    r = _tick(db, client)
    assert _desync_b_warnings(r) == [], _desync_b_warnings(r)
    assert client.playlist_calls == 0


def test_desync_b_no_expectation_no_desync(db, event):
    _three_songs(db, event)  # resets the in-memory expectation
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    client.state = _state(event, "t2")  # very first tick after process start
    r = _tick(db, client)
    assert _desync_b_warnings(r) == [], _desync_b_warnings(r)
    assert client.playlist_calls == 0


def test_desync_b_cooldown_warns_with_outlook_without_second_sync(db, event):
    _three_songs(db, event)
    client = TickClient(items=[_item("t1"), _item("t2"), _item("t3")])
    client.state = _state(event, "t1")
    _tick(db, client)
    client.state = _state(event, "t3")
    r = _tick(db, client)  # desync + auto-sync (sets the hourly cooldown)
    assert client.playlist_calls == 1
    client.state = _state(event, "t1")
    r = _tick(db, client)  # t3 -> t1 is the expected wrap change now: no new desync
    assert _desync_b_warnings(r) == []
    client.state = _state(event, "t2")  # t1 -> t2 deviation? expected after t1 is t2 -> no
    r = _tick(db, client)
    assert _desync_b_warnings(r) == []
    # force another deviation inside the cooldown window
    client.state = _state(event, "t3")
    r = _tick(db, client)  # t2 -> t3 is expected... use direct jump instead
    client.state = _state(event, "t1")
    _tick(db, client)
    client.state = _state(event, "t3")
    r = _tick(db, client, now=datetime.now(timezone.utc))
    msgs = [w["message"] for w in _desync_b_warnings(r)]
    assert msgs and "nächster Auto-Sync voraussichtlich" in msgs[0], msgs
    assert client.playlist_calls == 1  # still only the first sync (max once per hour)


# --- 5b: cover fallback - one get_track + TrackCache upsert, watchdog title/artist ---


def test_cover_fallback_fetches_once_and_caches(db, event):
    _accounts(db)
    _song(db, event, "t1", 1)
    client = TickClient(items=[_item("t1")])
    # playing a track with neither Song nor TrackCache row
    client.state = _state(event, "brand-new", name="Brandneu", artist="Neu")
    r = _tick(db, client)
    assert client.get_track_calls == ["brand-new"]  # exactly one get_track
    cache = db.get(TrackCache, "brand-new")
    assert cache is not None and cache.title == "Manual Song" and cache.duration_ms == 42000
    assert cache.cover_url == "http://img/64" and cache.cover_url_300 == "http://img/300"
    stored = json.loads(db.get(AppSetting, "watchdog_last").value)
    assert stored["current_title"] == "Brandneu" and stored["current_artist"] == "Neu"
    _tick(db, client)  # cache stands now -> no further API call (NFR-005)
    assert client.get_track_calls == ["brand-new"]


def test_daemon_path_adopts_watchdog_track_id_when_fresh_and_matching(db, event):
    # daemon report without DB match (title/artist), watchdog snapshot fresh with the
    # same normalized title/artist and a current_track that has a TrackCache row
    now = datetime.now(timezone.utc)
    db.add(TrackCache(spotify_track_id="wt1", title="Watch Song", artist="W", duration_ms=50000,
                      cover_url="http://img/w64", cover_url_300="http://img/w300", fetched_at=to_iso(now)))
    db.add(AppSetting(key="watchdog_last", value=json.dumps({
        "ts": to_iso(now), "warnings": [], "playing": True, "current_track": "wt1",
        "current_title": "Watch Song", "current_artist": "W", "progress_ms": 1000,
        "current_cover_url": "http://img/w64", "current_cover_url_300": "http://img/w300",
    })))
    dev = PlaybackDevice(name="pc", device_token_hash="h", last_seen=to_iso(now), spotify_process_status="running",
                         last_report_json=json.dumps({"playback": {"playing": True, "title": "Watch Song", "artist": "W", "position_ms": 2000}}),
                         restart_on_exit=1, listener_address="10.0.0.9:9753", created_at=to_iso(now))
    db.add(dev)
    db.commit()
    state = build_current_playback_state(db, now=now)
    assert state["source"] == "daemon"
    assert state["track_id"] == "wt1"  # adopted from the fresh watchdog snapshot
    assert state["song_id"] is None  # no queue highlight
    assert state["duration_ms"] == 50000  # from the TrackCache
    assert state["cover_url_300"] == "http://img/w300"


def test_daemon_path_ignores_watchdog_snapshot_with_mismatched_title(db, event):
    # D-479: the normalized title/artist match is the guard for the adoption - a snapshot
    # about a different track is never adopted, no matter its age
    now = datetime.now(timezone.utc)
    old = to_iso(now - timedelta(hours=2))
    db.add(TrackCache(spotify_track_id="wt1", title="Watch Song", artist="W", duration_ms=50000,
                      cover_url=None, cover_url_300=None, fetched_at=old))
    db.add(AppSetting(key="watchdog_last", value=json.dumps({
        "ts": old, "warnings": [], "playing": True, "current_track": "wt1",
        "current_title": "Ganz anderer Song", "current_artist": "W",
    })))
    dev = PlaybackDevice(name="pc", device_token_hash="h", last_seen=to_iso(now), spotify_process_status="running",
                         last_report_json=json.dumps({"playback": {"playing": True, "title": "Watch Song", "artist": "W", "position_ms": 2000}}),
                         restart_on_exit=1, listener_address="10.0.0.9:9753", created_at=to_iso(now))
    db.add(dev)
    db.commit()
    state = build_current_playback_state(db, now=now)
    assert state["track_id"] == "wt1"  # resolved via the TrackCache title/artist match (D-479), not the snapshot
    assert state["song_id"] is None


def test_daemon_path_adopts_track_id_beyond_freshness_window(db, event):
    # D-479: the watchdog only ticks every 60 s - the adoption must not depend on the
    # 5 s freshness window, otherwise the cover of an unknown track vanishes mid-song
    now = datetime.now(timezone.utc)
    old = to_iso(now - timedelta(hours=2))
    db.add(TrackCache(spotify_track_id="wt1", title="Watch Song", artist="W", duration_ms=50000,
                      cover_url="http://img/w64", cover_url_300="http://img/w300", fetched_at=old))
    db.add(AppSetting(key="watchdog_last", value=json.dumps({
        "ts": old, "warnings": [], "playing": True, "current_track": "wt1",
        "current_title": "Watch Song", "current_artist": "W",
        "current_cover_url": "http://img/wd64", "current_cover_url_300": "http://img/wd300",
    })))
    dev = PlaybackDevice(name="pc", device_token_hash="h", last_seen=to_iso(now), spotify_process_status="running",
                         last_report_json=json.dumps({"playback": {"playing": True, "title": "Watch Song", "artist": "W", "position_ms": 2000}}),
                         restart_on_exit=1, listener_address="10.0.0.9:9753", created_at=to_iso(now))
    db.add(dev)
    db.commit()
    for _ in range(3):  # repeated reads (reload simulation) stay stable
        state = build_current_playback_state(db, now=now)
        assert state["source"] == "daemon"
        assert state["track_id"] == "wt1"  # adopted even though the snapshot is hours old
        assert state["song_id"] is None  # still no queue highlight (MOD-385)
        assert state["cover_url"] == "http://img/w64"  # TrackCache wins over the snapshot (D-449)
        assert state["cover_url_300"] == "http://img/w300"


# --- 5e: shuffle auto-disable gate on foreign playlist ---


def test_watchdog_shuffle_disable_skipped_on_foreign_context(db, event, monkeypatch):
    _accounts(db)
    _song(db, event, "t1", 1)
    db.add(AppSetting(key="auto_disable_shuffle", value="1"))
    db.commit()
    calls = []

    async def fake_disable(db_, client, token, now_):
        calls.append(1)
        return True

    monkeypatch.setattr(jobs, "disable_active_shuffle", fake_disable)
    client = TickClient(items=[_item("t1")])
    # unknown track on a foreign playlist -> classification foreign_playlist -> gate blocks
    client.state = _state(event, "tX", shuffle=True, context_playlist=False)
    _tick(db, client)
    assert calls == []  # no disable while another playlist is the deviation
    # known track on the event playlist -> gate open -> disable runs (the stored
    # snapshot still says foreign until this tick is stored, so one extra tick)
    client.state = _state(event, "t1", shuffle=True, context_playlist=True)
    _tick(db, client)
    assert calls == []  # snapshot of the previous (foreign) tick still blocks
    _tick(db, client)
    assert calls == [1]


def test_heartbeat_shuffle_disable_gate_on_foreign_snapshot(db, event):
    # D-459 heartbeat path gate, DB-only: reads the stored watchdog snapshot
    now = datetime.now(timezone.utc)
    def set_wd(payload):
        row = db.get(AppSetting, "watchdog_last")
        if row is None:
            db.add(AppSetting(key="watchdog_last", value=json.dumps(payload)))
        else:
            row.value = json.dumps(payload)
        db.commit()

    set_wd({"ts": to_iso(now), "warnings": [], "playing": True, "current_track": "x",
            "current_title": "Fremd", "current_artist": "F", "foreign_context": True,
            "context_uri": "spotify:playlist:other"})
    assert jobs._shuffle_disable_foreign_gate(db) is True  # foreign_context flag
    # without the flag, the classification of the snapshot decides
    set_wd({"ts": to_iso(now), "warnings": [], "playing": True, "current_track": "x",
            "current_title": "Fremd", "current_artist": "F", "context_uri": "spotify:playlist:other"})
    assert jobs._shuffle_disable_foreign_gate(db) is True  # compute_queue_state == foreign_playlist
    # event playlist context -> gate open
    set_wd({"ts": to_iso(now), "warnings": [], "playing": True, "current_track": "x",
            "current_title": "Fremd", "current_artist": "F",
            "context_uri": f"spotify:playlist:{event.active_playlist_id}"})
    assert jobs._shuffle_disable_foreign_gate(db) is False
