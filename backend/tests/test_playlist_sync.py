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
