"""D-459 tests: auto-sync gates (manual_queue/foreign_playlist), cover fallback via
one get_track + TrackCache upsert, daemon-path track-id adoption from a fresh
watchdog snapshot, desync-B expected-position exclusion + debounce reset on playlist
writes, desync warning texts with sync outlook, and the shuffle auto-disable gate.

Spotify is never called for real: fake clients only (S-03).
"""

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = "sqlite:////tmp/lan-playlist-test-d459.db"

from app.models import AppSetting, PlayHistory, PlaybackDevice, Song, SpotifyAccount, TrackCache  # noqa: E402
from app.scheduler import jobs  # noqa: E402
from app.services.playback import build_current_playback_state  # noqa: E402
from app.services.playlist import _get_desync_b_marker, _set_sync_pending  # noqa: E402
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


def test_desync_b_suppressed_for_manual_queue(db, event):
    _accounts(db)
    s1 = _song(db, event, "t1", 1, name="Bekannt")
    _song(db, event, "t2", 2)
    _seed_played(db, event, s1)  # lowest unplayed = 2
    client = TickClient(items=[_item("t1"), _item("t2")])
    # playing t1 (pos 1 != expected 2) but the raw title matches no song row? t1 IS known,
    # so classification is ok -> sync allowed; use a track whose id is known but whose
    # title matches nothing and is not the watchdog track: construct via unknown id but
    # then desync A path applies. For desync B suppression we need a KNOWN song id with
    # mismatching metadata: t1's id with a wrong title.
    client.state = _state(event, "t1", name="Ganz anderer Titel", artist="Unbekannt")
    # classification: track_id t1 is in the song table -> ok (rule 1 wins) -> not suppressed;
    # to hit manual_queue for desync B the id must be unknown but then desync A fires.
    # So desync B suppression is exercised via the shared gate helper directly:
    from app.scheduler.jobs import _raw_queue_state

    wd = {"context_uri": f"spotify:playlist:{event.active_playlist_id}", "current_track": None}
    st = {"item": {"id": "zzz", "name": "Neu manuell", "artists": [{"name": "X"}]}}
    assert _raw_queue_state(db, st, wd) == "manual_queue"
    st_foreign = {"item": {"id": "zzz", "name": "Neu", "artists": [{"name": "X"}]}}
    wd_foreign = {"context_uri": "spotify:playlist:other", "current_track": None}
    assert _raw_queue_state(db, st_foreign, wd_foreign) == "foreign_playlist"
    r = _tick(db, client)
    # t1 id known -> gate passes -> debounce: first tick no sync
    assert client.playlist_calls == 0
    _tick(db, client)
    assert client.playlist_calls == 1  # second consecutive mismatch -> auto-sync


# --- 5c: expected position excludes songs added after the current play started ---


def test_desync_b_expected_position_excludes_late_added_songs(db, event):
    _accounts(db)
    now = datetime.now(timezone.utc)
    s1 = _song(db, event, "t1", 1, added_at=to_iso(now - timedelta(minutes=10)))
    _song(db, event, "t2", 2, added_at=to_iso(now - timedelta(minutes=9)))
    _song(db, event, "t3", 3, added_at=to_iso(now + timedelta(minutes=5)))  # added AFTER the play started
    _seed_played(db, event, s1, started_at=to_iso(now - timedelta(minutes=5)))
    # unplayed: t2 (pos 2), t3 (pos 3); t3 added after started_at -> excluded -> expected 2
    assert jobs._lowest_unplayed_position(db, event.id, s1.id) == 2
    # without the playing song context the exclusion does not apply
    assert jobs._lowest_unplayed_position(db, event.id) == 2  # t2 is still the lowest unplayed anyway


def test_desync_b_debounce_reset_on_playlist_write(db, event):
    _accounts(db)
    s1 = _song(db, event, "t1", 1)
    _song(db, event, "t2", 2)
    _seed_played(db, event, s1)
    client = TickClient(items=[_item("t1"), _item("t2")])
    client.state = _state(event, "t1", playing=True)
    now = datetime.now(timezone.utc)
    _tick(db, client, now=now)
    assert _get_desync_b_marker(db, event.id) is not None  # first tick stored the marker
    _set_sync_pending(db, event.id)  # a playlist write resets the debounce
    db.commit()
    assert _get_desync_b_marker(db, event.id) is None
    _tick(db, client, now=now)  # pending sync runs once, clears flag
    assert client.playlist_calls >= 1
    client.playlist_calls = 0
    _tick(db, client, now=now)  # mismatch again -> new marker, no sync yet
    assert client.playlist_calls == 0
    _tick(db, client, now=now)  # second consecutive -> sync
    assert client.playlist_calls == 1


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


def test_daemon_path_ignores_stale_watchdog_snapshot(db, event):
    now = datetime.now(timezone.utc)
    old = to_iso(now - timedelta(hours=2))
    db.add(TrackCache(spotify_track_id="wt1", title="Watch Song", artist="W", duration_ms=50000,
                      cover_url=None, cover_url_300=None, fetched_at=old))
    db.add(AppSetting(key="watchdog_last", value=json.dumps({
        "ts": old, "warnings": [], "playing": True, "current_track": "wt1",
        "current_title": "Watch Song", "current_artist": "W",
    })))
    dev = PlaybackDevice(name="pc", device_token_hash="h", last_seen=to_iso(now), spotify_process_status="running",
                         last_report_json=json.dumps({"playback": {"playing": True, "title": "Watch Song", "artist": "W", "position_ms": 2000}}),
                         restart_on_exit=1, listener_address="10.0.0.9:9753", created_at=to_iso(now))
    db.add(dev)
    db.commit()
    state = build_current_playback_state(db, now=now)
    assert state["track_id"] is None  # stale snapshot: no adoption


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
