"""MOD-383 (T1): playlist sync stores TrackCache metadata on new Song rows, repairs
ID-titled rows in the same run, and the public/admin display falls back DB-only.

Spotify is never called: the client is a fake (S-03).
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models import Song, TrackCache  # noqa: E402
from app.services.playlist import song_display_fields, sync_playlist_from_spotify  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


def _item(tid, name=None, artist="Künstler", duration_ms=1000):
    name = name or f"Song {tid}"
    return {"item": {"id": tid, "type": "track", "name": name,
                     "artists": [{"name": artist}], "duration_ms": duration_ms,
                     "album": {"images": [{"url": f"http://img/{tid}"}]}}}


class FakeSyncClient:
    """Serves one page of playlist items; get_playlist is not needed for the sync."""

    def __init__(self, items):
        self._items = items
        self.calls = 0

    async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
        self.calls += 1
        page = self._items[offset:offset + limit]
        nxt = offset + limit < len(self._items)
        # paging object per D-072: total/limit/offset/next
        return {"items": page, "total": len(self._items), "limit": limit, "offset": offset, "next": "x" if nxt else None}


def _run_sync(db, event, client):
    return asyncio.run(sync_playlist_from_spotify(db, client, event, "admin-token"))


def test_sync_creates_songs_with_cache_metadata(db, event):
    """MOD-383: the flush after TrackCache makes the Song-creation loop see the cache,
    so new songs get title/artist/duration instead of title=tid, artist="", 0."""
    client = FakeSyncClient([_item("a" * 22), _item("b" * 22, name="Zweites", artist="Band", duration_ms=4321)])
    result = _run_sync(db, event, client)
    assert result["synced"] is True and result["added"] == 2
    songs = {s.spotify_track_id: s for s in db.execute(select(Song)).scalars().all()}
    assert songs["a" * 22].title == "Song " + "a" * 22
    assert songs["a" * 22].artist == "Künstler"
    assert songs["a" * 22].duration_ms == 1000
    assert songs["b" * 22].title == "Zweites" and songs["b" * 22].duration_ms == 4321
    caches = {c.spotify_track_id: c for c in db.execute(select(TrackCache)).scalars().all()}
    assert caches["a" * 22].cover_url == f"http://img/{'a' * 22}"


def test_sync_repairs_existing_id_titled_rows(db, event):
    """MOD-383: a Song row with title == spotify_track_id (or empty artist) is repaired
    from the TrackCache in the same sync run; duration only when it was 0."""
    now = to_iso(datetime.now(timezone.utc))
    broken = Song(event_id=event.id, spotify_track_id="c" * 22, title="c" * 22, artist="", duration_ms=0,
                  added_by_user_id=None, added_at=now, position_in_playlist=1)
    partial = Song(event_id=event.id, spotify_track_id="d" * 22, title="Guter Titel", artist="", duration_ms=0,
                   added_by_user_id=None, added_at=now, position_in_playlist=2)
    intact = Song(event_id=event.id, spotify_track_id="e" * 22, title="OK", artist="A", duration_ms=999,
                  added_by_user_id=None, added_at=now, position_in_playlist=3)
    db.add_all([broken, partial, intact])
    db.add(TrackCache(spotify_track_id="c" * 22, title="Repariert", artist="Fix", duration_ms=555, cover_url=None, fetched_at=now))
    db.add(TrackCache(spotify_track_id="d" * 22, title="Cache-Titel", artist="Cache-Interpret", duration_ms=777, cover_url=None, fetched_at=now))
    db.add(TrackCache(spotify_track_id="e" * 22, title="Anderer", artist="B", duration_ms=1, cover_url=None, fetched_at=now))
    db.commit()
    client = FakeSyncClient([_item("c" * 22, name="Repariert", artist="Fix", duration_ms=555),
                             _item("d" * 22, name="Cache-Titel", artist="Cache-Interpret", duration_ms=777),
                             _item("e" * 22, name="Anderer", artist="B", duration_ms=1)])
    _run_sync(db, event, client)
    db.expire_all()
    assert db.get(Song, broken.id).title == "Repariert"
    assert db.get(Song, broken.id).artist == "Fix"
    assert db.get(Song, broken.id).duration_ms == 555
    # empty artist triggers the repair too, title comes from the cache as well
    assert db.get(Song, partial.id).title == "Cache-Titel"
    assert db.get(Song, partial.id).artist == "Cache-Interpret"
    assert db.get(Song, partial.id).duration_ms == 777
    # untouched row: condition not met (good title, non-empty artist)
    assert db.get(Song, intact.id).title == "OK"
    assert db.get(Song, intact.id).duration_ms == 999


def test_song_display_fields_fallback_chain(db, event):
    """MOD-383: display chain Song -> TrackCache -> raw track id, DB-only."""
    now = to_iso(datetime.now(timezone.utc))
    good = Song(event_id=event.id, spotify_track_id="g" * 22, title="Titel", artist="A", duration_ms=10,
                added_by_user_id=None, added_at=now, position_in_playlist=1)
    db.add(good)
    db.add(TrackCache(spotify_track_id="h" * 22, title="Cache", artist="C", duration_ms=42, cover_url=None, fetched_at=now))
    broken = Song(event_id=event.id, spotify_track_id="h" * 22, title="h" * 22, artist="", duration_ms=0,
                  added_by_user_id=None, added_at=now, position_in_playlist=2)
    db.add(broken)
    lonely = Song(event_id=event.id, spotify_track_id="i" * 22, title="i" * 22, artist="", duration_ms=0,
                  added_by_user_id=None, added_at=now, position_in_playlist=3)
    db.add(lonely)
    db.commit()
    cache = db.get(TrackCache, "h" * 22)
    assert song_display_fields(good, None) == ("Titel", "A", 10)
    # broken row + cache: cache title/artist, duration from cache because Song has 0
    assert song_display_fields(broken, cache) == ("Cache", "C", 42)
    # no cache at all: raw id is the last-resort title
    assert song_display_fields(lonely, None) == ("i" * 22, "", 0)
    # non-zero song duration wins over the cache duration
    broken2 = Song(event_id=event.id, spotify_track_id="h" * 22, title="h" * 22, artist="", duration_ms=9,
                   added_by_user_id=None, added_at=now, position_in_playlist=4)
    assert song_display_fields(broken2, cache) == ("Cache", "C", 9)



# --- D-529: the playlist sync must never hold the SQLite write lock across an await ---

async def test_sync_holds_no_write_lock_across_await_points(file_db):
    """D-529: multi-page pagination with the sync parked mid-fetch - parallel writers
    on other connections (a metrics-style BEGIN IMMEDIATE upsert and a second session
    write) must complete immediately without 'database is locked'. With the old
    flush-during-pagination code the sync held the write lock across the await and
    the writers blocked until the gate was released."""
    import time

    from sqlalchemy import text

    from app.models import AppSetting
    from tests.conftest import GatedPagesClient

    session, session_factory, event = file_db
    items = [_item(f"{i:022d}", name=f"Song {i}") for i in range(250)]  # 3 pages of 100
    client = GatedPagesClient(items, gate_after_call=2)

    errors: list[str] = []

    def parallel_writer():
        # (a) metrics-style upsert on its own connection starting with BEGIN IMMEDIATE
        engine = session.get_bind()
        try:
            with engine.connect() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                conn.execute(text("INSERT INTO app_settings (key, value) VALUES ('probe_lock', '1')"))
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"begin-immediate writer: {exc}")
        # (b) a second session writer (own connection via the file engine's pool)
        s2 = session_factory()
        try:
            s2.add(AppSetting(key="probe_session", value="1"))
            s2.commit()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"second session writer: {exc}")
        finally:
            s2.close()

    sync_task = asyncio.create_task(sync_playlist_from_spotify(session, client, event, "admin-token"))
    # wait until the sync reached the gated page 2 (bounded, no fixed sleep)
    for _ in range(200):
        if client.calls >= 2:
            break
        await asyncio.sleep(0.01)
    assert client.calls == 2  # sync parked on the gated page
    t0 = time.monotonic()
    await asyncio.to_thread(parallel_writer)
    elapsed = time.monotonic() - t0
    client.gate.set()
    result = await sync_task
    assert result["synced"] is True and result["total"] == 250 and result["added"] == 250
    assert not errors, errors
    assert elapsed < 1.0, f"parallel writers blocked for {elapsed:.2f}s while the sync was between pages"
    # the reconcile itself still landed in the DB
    assert session.execute(select(Song)).scalars().first() is not None


async def test_run_bg_watchdog_tick_during_running_sync_no_timeout(file_db, monkeypatch):
    """D-529/D-530: a background watchdog tick scheduled on the main loop while a
    playlist sync is parked between page fetches must complete without TimeoutError
    and without its DB commit blocking on the sync's (no longer held) write lock."""
    from app.models import AppSetting
    from app.scheduler import jobs
    from tests.conftest import GatedPagesClient

    session, session_factory, event = file_db
    monkeypatch.setattr(jobs, "_main_loop", asyncio.get_running_loop())
    items = [_item(f"{i:022d}") for i in range(150)]  # 2 pages
    client = GatedPagesClient(items, gate_after_call=2)

    sync_task = asyncio.create_task(sync_playlist_from_spotify(session, client, event, "admin-token"))
    # bounded wait until the sync is parked on the gated page (no fixed sleep)
    for _ in range(200):
        if client.calls >= 2:
            break
        await asyncio.sleep(0.01)
    assert client.calls == 2  # sync parked on the gated page

    done: list[bool] = []

    def bg_factory(fresh_client: bool):
        async def _tick():
            # a real short DB write + commit on a second session/connection, like the
            # watchdog tick's snapshot write does
            s2 = session_factory()
            try:
                s2.add(AppSetting(key="watchdog_probe", value="1"))
                s2.commit()
                done.append(True)
            finally:
                s2.close()
        return _tick()

    # _run_bg blocks the calling thread until the main-loop coroutine finishes -
    # run it from a worker thread exactly like request_watchdog_tick does
    await asyncio.to_thread(lambda: jobs._run_bg(bg_factory))
    assert done == [True]  # completed while the sync was still parked -> no TimeoutError
    client.gate.set()
    result = await sync_task
    assert result["synced"] is True and result["total"] == 150


# --- D-567: concurrent heartbeat + sync + add_song must never hit "database is locked" ---


def _d567_beat(pos):
    return {
        "spotify_process_status": "running",
        "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": pos},
        "audio_devices": [{"id": "d1", "name": "Spk", "is_default": True}],
        "default_device": "d1",
    }


class _D567AddClient:
    """Fake Spotify client for add_song (S-03: no real call)."""

    async def get_track(self, tid, token):
        return {"name": f"Song {tid}", "artists": [{"name": "A"}], "duration_ms": 5000, "album": {"images": []}}

    async def add_items(self, playlist_id, uris, token):
        return {"snapshot_id": "snap-add"}


async def test_d567_concurrent_heartbeat_sync_add_song_no_lock_errors(file_db):
    """D-567: heartbeat + playlist sync + add_song in parallel on a file-backed WAL DB
    - no OperationalError 'database is locked' anywhere, the heartbeat answers fast,
    and all three land their writes."""
    import threading
    import time

    from app.models import Event, EventConfig, PlaybackDevice
    from app.routes import device as device_routes
    from app.services.playback import hash_token
    from app.services.playlist import add_song
    from tests.conftest import GatedPagesClient

    session, session_factory, event = file_db
    seed = session_factory()
    seed.add(PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), restart_on_exit=1, created_at=to_iso(datetime.now(timezone.utc))))
    seed.add(Song(event_id=event.id, spotify_track_id="trk-cur", title="Testlied", artist="Künstler",
                  duration_ms=200000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=1))
    seed.commit()
    seed.close()

    errors: list[str] = []
    hb_secs: list[float] = []

    def run_heartbeat(pos):
        s2 = session_factory()
        try:
            t0 = time.monotonic()
            res = device_routes.heartbeat(_d567_beat(pos), db=s2, x_device_token="tok")
            hb_secs.append(time.monotonic() - t0)
            assert res.get("ok") is True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"heartbeat: {exc!r}")
        finally:
            s2.close()

    def run_add_song():
        s2 = session_factory()
        try:
            ev2 = s2.get(Event, event.id)
            config = s2.get(EventConfig, event.id)
            asyncio.run(add_song(s2, _D567AddClient(), ev2, config, "d" * 22, "tok", user=None))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"add_song: {exc!r}")
        finally:
            s2.close()

    # trk-cur is part of the synced playlist so the heartbeat's song survives the reconcile
    items = [_item("trk-cur", name="Testlied", artist="Künstler", duration_ms=200000)] + [_item(f"{i:022d}") for i in range(250)]  # 3 pages, parked on page 2
    client = GatedPagesClient(items, gate_after_call=2)
    sync_task = asyncio.create_task(sync_playlist_from_spotify(session, client, event, "admin-token"))
    # bounded wait until the sync is parked between page fetches (no fixed sleep)
    for _ in range(200):
        if client.calls >= 2:
            break
        await asyncio.sleep(0.01)
    assert client.calls == 2  # sync parked between page fetches

    threads = [
        threading.Thread(target=run_heartbeat, args=(3000,)),
        threading.Thread(target=run_heartbeat, args=(4000,)),
        threading.Thread(target=run_add_song),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    client.gate.set()
    result = await sync_task

    assert result["synced"] is True and result["total"] == 251
    assert not errors, errors
    assert not any("database is locked" in e for e in errors)
    assert hb_secs and max(hb_secs) < 5.0, f"heartbeat must answer fast, took {hb_secs}"
    # all writes landed: the sync reconciled all 250 songs and the heartbeat's play
    # observation was recorded (the concurrently added song may legitimately be
    # removed again by the sync, depending on thread order - not asserted here)
    check = session_factory()
    try:
        from app.models import PlayHistory

        assert check.execute(select(func.count(Song.id)).where(Song.event_id == event.id)).scalar_one() >= 251
        assert check.execute(select(func.count(PlayHistory.id)).where(PlayHistory.event_id == event.id)).scalar_one() >= 1
    finally:
        check.close()


# --- F3: every sync must set position_in_playlist 1..N in the exact Spotify item order ---

class _PagedClient:
    """F3: paginated items (limit 100) plus get_playlist for the snapshot/meta paths."""

    def __init__(self, items, snapshot="snap-f3"):
        self._items = items
        self._snapshot = snapshot
        self.calls = 0

    async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
        self.calls += 1
        page = self._items[offset:offset + limit]
        nxt = offset + limit < len(self._items)
        return {"items": page, "total": len(self._items), "limit": limit, "offset": offset, "next": "x" if nxt else None}

    async def get_playlist(self, playlist_id, token):
        return {"id": playlist_id, "snapshot_id": self._snapshot, "name": "P", "public": True,
                "items": {"total": len(self._items)}}


def _seed_reversed(db, event, tids):
    """F3: seed the DB in the exact REVERSE of the upcoming Spotify order (positions 1..N)."""
    now = to_iso(datetime.now(timezone.utc))
    for pos, tid in enumerate(reversed(tids), start=1):
        db.add(Song(event_id=event.id, spotify_track_id=tid, title=f"Song {tid}", artist="K",
                    duration_ms=1000, added_by_user_id=None, added_at=now, position_in_playlist=pos))
    db.commit()


def _assert_spotify_order(db, event, tids):
    """F3: DB positions 1..N in Spotify order AND the queue query (order_by position, id)
    returns exactly that order."""
    songs = db.execute(
        select(Song).where(Song.event_id == event.id, Song.removed_at.is_(None))
        .order_by(Song.position_in_playlist, Song.id)
    ).scalars().all()
    assert [s.spotify_track_id for s in songs] == tids, "queue order != spotify order"
    by_tid = {s.spotify_track_id: s.position_in_playlist for s in songs}
    for i, tid in enumerate(tids, start=1):
        assert by_tid[tid] == i, f"{tid}: position_in_playlist {by_tid[tid]} != {i}"


def _f3_tids(n=250):
    return [f"{i:022d}" for i in range(n)]


def test_f3_sync_playlist_from_spotify_positions_match_spotify_order_250_items(db, event):
    """F3: >100 items (3 pages, limit 100) with the DB seeded in reverse order - after the
    sync, position_in_playlist must be 1..N in exactly the GET /items order."""
    tids = _f3_tids()
    _seed_reversed(db, event, tids)
    client = _PagedClient([_item(t) for t in tids])
    result = asyncio.run(sync_playlist_from_spotify(db, client, event, "admin-token"))
    assert result["synced"] is True and result["total"] == 250
    assert client.calls == 3, f"F3: pagination must fetch all 3 pages, got {client.calls}"
    db.expire_all()
    _assert_spotify_order(db, event, tids)


def test_f3_sync_event_playlist_positions_match_spotify_order_250_items(db, event):
    """F3: the watchdog/event-driven path sync_event_playlist must produce the same order."""
    from app.services.playlist import sync_event_playlist

    tids = _f3_tids()
    _seed_reversed(db, event, tids)
    client = _PagedClient([_item(t) for t in tids])
    result = asyncio.run(sync_event_playlist(db, client, event, "admin-token"))
    assert result["synced"] is True and result["total"] == 250
    db.expire_all()
    _assert_spotify_order(db, event, tids)


def test_f3_ensure_playlist_synced_positions_match_spotify_order_250_items(db, event):
    """F3: the snapshot-gated path ensure_playlist_synced must produce the same order."""
    from app.services.playlist import ensure_playlist_synced

    tids = _f3_tids()
    _seed_reversed(db, event, tids)
    client = _PagedClient([_item(t) for t in tids])
    result = asyncio.run(ensure_playlist_synced(db, client, event, "admin-token"))
    assert result["synced"] is True and not result.get("skipped")
    db.expire_all()
    _assert_spotify_order(db, event, tids)


def test_f3_renumber_positions_sees_pending_position_updates(db, event):
    """F3 root cause pin: renumber_positions must see pending (unflushed) position updates -
    the session runs with autoflush=False, so without the flush it renumbers in the OLD order."""
    from app.services.playlist import renumber_positions

    tids = _f3_tids(5)
    _seed_reversed(db, event, tids)
    # simulate the sync's per-song assignment (pending, unflushed) without committing
    for pos, tid in enumerate(tids, start=1):
        db.execute(select(Song).where(Song.event_id == event.id, Song.spotify_track_id == tid)).scalar_one().position_in_playlist = pos
    renumber_positions(db, event.id)
    db.expire_all()
    _assert_spotify_order(db, event, tids)
