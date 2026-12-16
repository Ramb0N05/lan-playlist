"""MOD-383 (T1): playlist sync stores TrackCache metadata on new Song rows, repairs
ID-titled rows in the same run, and the public/admin display falls back DB-only.

Spotify is never called: the client is a fake (S-03).
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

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
    await asyncio.sleep(0.1)  # let the sync reach the gated page 2
    assert client.calls == 2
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
    await asyncio.sleep(0.1)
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
