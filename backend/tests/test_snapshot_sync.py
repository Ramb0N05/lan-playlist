"""WP-1 (D-079): snapshot-gated playlist sync.

ensure_playlist_synced costs exactly one get_playlist call per invocation and
only loads the paginated items when the snapshot is unknown/changed or the
event has no song rows; after add/remove/reorder the stored snapshot is adopted
from the write response so the next call skips the item fetch.

Spotify is never called: the client is a fake (S-03).
"""

import asyncio
import os
import sys
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models import AppSetting, Song  # noqa: E402
from app.services.playlist import (  # noqa: E402
    add_song,
    ensure_playlist_synced,
    remove_song_async,
    reorder_song,
    _get_stored_snapshot,
)
from app.timeutil import to_iso  # noqa: E402


def _item(tid, name=None):
    return {"item": {"id": tid, "type": "track", "name": name or f"Song {tid}",
                     "artists": [{"name": "Künstler"}], "duration_ms": 1000,
                     "album": {"images": [{"url": f"http://img/{tid}"}]}}}


class FakeClient:
    def __init__(self, snapshot="snap-1", items=None):
        self.snapshot = snapshot
        self.items = list(items or [])
        self.get_playlist_calls = 0
        self.get_items_calls = 0
        self.add_calls = 0
        self.remove_calls = 0
        self.reorder_calls = 0

    async def get_playlist(self, playlist_id, token):
        self.get_playlist_calls += 1
        return {"snapshot_id": self.snapshot, "items": {"total": len(self.items)}}

    async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
        self.get_items_calls += 1
        page = self.items[offset:offset + limit]
        nxt = offset + limit < len(self.items)
        return {"items": page, "total": len(self.items), "limit": limit, "offset": offset, "next": "x" if nxt else None}

    async def get_track(self, track_id, token):
        return {"id": track_id, "name": "Neuer Song", "artists": [{"name": "Band"}],
                "duration_ms": 2000, "album": {"images": []}}

    async def add_items(self, playlist_id, uris, token, position=None):
        self.add_calls += 1
        self.snapshot = f"snap-add-{self.add_calls}"
        return {"snapshot_id": self.snapshot}

    async def remove_items(self, playlist_id, uris, snapshot_id, token):
        self.remove_calls += 1
        self.remove_uris = list(uris)
        self.snapshot = f"snap-del-{self.remove_calls}"
        return {"snapshot_id": self.snapshot}

    async def reorder_items(self, playlist_id, range_start, insert_before, token, snapshot_id=None):
        self.reorder_calls += 1
        self.snapshot = f"snap-re-{self.reorder_calls}"
        return {"snapshot_id": self.snapshot}


def _run(coro):
    return asyncio.run(coro)


def _add_song_row(db, event, tid="a" * 22):
    song = Song(event_id=event.id, spotify_track_id=tid, title=f"Song {tid}", artist="A",
                duration_ms=1000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
                position_in_playlist=1)
    db.add(song)
    db.commit()
    return song


def test_unchanged_snapshot_skips_item_fetch(db, event):
    client = FakeClient(snapshot="snap-1", items=[_item("a" * 22)])
    _run(ensure_playlist_synced(db, client, event, "tok"))  # initial sync stores snap-1
    assert client.get_items_calls >= 1
    assert _get_stored_snapshot(db, event.id) == "snap-1"
    client.get_playlist_calls = 0
    client.get_items_calls = 0
    result = _run(ensure_playlist_synced(db, client, event, "tok"))
    assert result["skipped"] is True
    assert client.get_playlist_calls == 1  # exactly one playlists call
    assert client.get_items_calls == 0  # no item fetch


def test_changed_snapshot_loads_items(db, event):
    client = FakeClient(snapshot="snap-1", items=[_item("a" * 22)])
    _run(ensure_playlist_synced(db, client, event, "tok"))
    client.snapshot = "snap-2"  # external change
    client.get_items_calls = 0
    result = _run(ensure_playlist_synced(db, client, event, "tok"))
    assert result.get("skipped") is not True
    assert client.get_items_calls >= 1
    assert _get_stored_snapshot(db, event.id) == "snap-2"


def test_missing_snapshot_in_response_loads_items(db, event):
    client = FakeClient(snapshot=None, items=[_item("a" * 22)])
    _add_song_row(db, event)
    result = _run(ensure_playlist_synced(db, client, event, "tok"))
    assert result.get("skipped") is not True
    assert client.get_items_calls >= 1


def test_zero_song_rows_loads_items_even_with_matching_snapshot(db, event):
    client = FakeClient(snapshot="snap-1", items=[_item("a" * 22)])
    db.add(AppSetting(key=f"playlist_snapshot_id_{event.id}", value="snap-1"))
    db.commit()  # no Song rows at all
    result = _run(ensure_playlist_synced(db, client, event, "tok"))
    assert result.get("skipped") is not True
    assert client.get_items_calls >= 1


def test_add_song_adopts_snapshot_and_skips_refetch(db, event, user):
    from app.models import EventConfig

    client = FakeClient(snapshot="snap-1", items=[_item("a" * 22)])
    _add_song_row(db, event)
    _run(ensure_playlist_synced(db, client, event, "tok"))  # store snap-1
    config = db.get(EventConfig, event.id)
    song = _run(add_song(db, client, event, config, "b" * 22, "tok", user=None))
    assert song.position_in_playlist == 2
    assert _get_stored_snapshot(db, event.id) == "snap-add-1"
    client.get_items_calls = 0
    result = _run(ensure_playlist_synced(db, client, event, "tok"))
    assert result["skipped"] is True
    assert client.get_items_calls == 0  # no refetch after own write


def test_add_song_makes_no_get_playlist_call(db, event):
    """WP-2 (D-080): _next_position is DB-only (song row count + 1); add_song
    never calls get_playlist anymore."""
    from app.models import EventConfig

    class NoPlaylistClient(FakeClient):
        async def get_playlist(self, playlist_id, token):
            raise AssertionError("get_playlist must not be called by add_song (WP-2)")

    client = NoPlaylistClient(items=[])
    _add_song_row(db, event, "a" * 22)
    config = db.get(EventConfig, event.id)
    song = _run(add_song(db, client, event, config, "b" * 22, "tok", user=None))
    assert song.position_in_playlist == 2  # 1 existing row + 1
    assert client.add_calls == 1


def test_remove_and_reorder_adopt_snapshot(db, event, user):
    client = FakeClient(snapshot="snap-1", items=[_item("a" * 22), _item("b" * 22)])
    song_a = _add_song_row(db, event, "a" * 22)
    song_b = _add_song_row(db, event, "b" * 22)
    _run(ensure_playlist_synced(db, client, event, "tok"))
    _run(remove_song_async(db, client, event, song_b, "tok", actor=user))
    assert _get_stored_snapshot(db, event.id) == "snap-del-1"
    _run(reorder_song(db, client, event, song_a, 1, "tok", actor=user))
    assert _get_stored_snapshot(db, event.id) == "snap-re-1"
    client.get_items_calls = 0
    result = _run(ensure_playlist_synced(db, client, event, "tok"))
    assert result["skipped"] is True
    assert client.get_items_calls == 0
