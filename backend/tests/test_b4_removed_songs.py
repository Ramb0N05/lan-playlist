"""B4: removed songs - played songs removed from the Spotify playlist stay as
ENTFERNT (removed_at set), unplayed songs are hard-deleted; re-add charges the
budget like a normal add; play-stats clear deletes removed rows permanently.

Spotify is never called: the client is a fake (S-03).
"""

import asyncio
import os
import sys
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models import PlayHistory, PlaybackDevice, Song, SongPlayCounter, TrackWaveformRecording  # noqa: E402
from app.services.play_counters import bump_counter  # noqa: E402
from app.services.playlist import (  # noqa: E402
    PlaylistError,
    delete_removed_songs,
    readd_song,
    remove_song_async,
    sync_playlist_from_spotify,
)
from app.services.playback import hash_token  # noqa: E402
from app.timeutil import to_iso, utcnow_iso  # noqa: E402


def _item(tid, name=None, artist="Künstler", duration_ms=1000):
    name = name or f"Song {tid}"
    return {"item": {"id": tid, "type": "track", "name": name,
                     "artists": [{"name": artist}], "duration_ms": duration_ms,
                     "album": {"images": [{"url": f"http://img/{tid}"}]}}}


class FakeSyncClient:
    def __init__(self, items):
        self._items = items

    async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
        page = self._items[offset:offset + limit]
        nxt = offset + limit < len(self._items)
        return {"items": page, "total": len(self._items), "limit": limit, "offset": offset, "next": "x" if nxt else None}


class FakeRemoveClient:
    async def get_playlist(self, playlist_id, token):
        return {"snapshot_id": "snap-1"}

    async def remove_items(self, playlist_id, uris, snapshot_id, token):
        return {"snapshot_id": "snap-2"}

    async def add_items(self, playlist_id, uris, token, position=None):
        return {"snapshot_id": "snap-3"}


def _song(db, event, tid, title="Lied", artist="Künstler", duration_ms=60000, position=1, user_id=None, removed_at=None):
    s = Song(event_id=event.id, spotify_track_id=tid, title=title, artist=artist, duration_ms=duration_ms,
             added_by_user_id=user_id, added_at=to_iso(datetime.now(timezone.utc)),
             position_in_playlist=position, removed_at=removed_at)
    db.add(s)
    db.commit()
    return s


def _run(coro):
    return asyncio.run(coro)


def _sync(db, event, items):
    return _run(sync_playlist_from_spotify(db, FakeSyncClient(items), event, "tok"))


# --- reconcile: played -> removed_at, unplayed -> hard delete, playing -> removed ---


def test_b4_reconcile_marks_played_song_removed_and_keeps_counter(db, event):
    played = _song(db, event, "p" * 22, position=1)
    unplayed = _song(db, event, "u" * 22, position=2)
    db.add(PlayHistory(event_id=event.id, song_id=played.id, spotify_track_id=played.spotify_track_id,
                     started_at=utcnow_iso(), observed_via="daemon"))
    bump_counter(db, event.id, "p" * 22, plays=1, partial_plays=0)
    db.commit()
    result = _sync(db, event, [_item("x" * 22)])  # both songs left the Spotify playlist
    assert result["removed"] == 2
    db.expire_all()
    assert db.get(Song, played.id).removed_at is not None
    assert db.get(Song, unplayed.id) is None  # unplayed -> hard delete
    # S1: the play history of the ENTFERNT song is KEPT now (only hard-deleted songs
    # lose their history via CASCADE); the counter deliberately survives (D-457)
    assert db.execute(select(PlayHistory.id).where(PlayHistory.song_id == played.id)).first() is not None
    assert db.get(SongPlayCounter, (event.id, "p" * 22)).plays == 1


def test_b4_reconcile_counter_counts_as_played(db, event):
    song = _song(db, event, "c" * 22, position=1)
    bump_counter(db, event.id, "c" * 22, plays=0, partial_plays=1)  # partial play only
    db.commit()
    _sync(db, event, [])
    # empty spotify_order -> SAFETY path keeps everything
    assert db.get(Song, song.id).removed_at is None
    _sync(db, event, [_item("y" * 22)])
    db.expire_all()
    assert db.get(Song, song.id).removed_at is not None


def test_b4_reconcile_currently_playing_counts_as_played(db, event):
    song = _song(db, event, "t" * 22, title="Aktuell", artist="Künstler", position=1)
    device = PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(datetime.now(timezone.utc)),
                            spotify_process_status="running",
                            last_report_json='{"playback": {"playing": true, "title": "Aktuell", "artist": "Künstler", "position_ms": 100}}',
                            restart_on_exit=1, listener_address="127.0.0.1:9753", created_at=to_iso(datetime.now(timezone.utc)))
    db.add(device)
    db.commit()
    _sync(db, event, [_item("z" * 22)])  # song no longer in the Spotify playlist but still playing
    db.expire_all()
    assert db.get(Song, song.id).removed_at is not None


def test_b4_reconcile_clears_removed_when_back_in_spotify(db, event):
    song = _song(db, event, "r" * 22, position=1, removed_at=utcnow_iso())
    db.commit()
    _sync(db, event, [_item("r" * 22)])
    db.expire_all()
    assert db.get(Song, song.id).removed_at is None
    assert db.get(Song, song.id).position_in_playlist == 1


# --- remove_song_async: both paths ---


def test_b4_remove_song_async_played_marks_removed(db, event, user):
    song = _song(db, event, "m" * 22, position=1, user_id=user.id, duration_ms=60000)
    db.add(PlayHistory(event_id=event.id, song_id=song.id, spotify_track_id=song.spotify_track_id,
                     started_at=utcnow_iso(), observed_via="web_api"))
    from app.models import EventConfig, UserEventState
    from app.services import budget

    config = db.get(EventConfig, event.id)
    state = budget.ensure_state(db, event, config, user.id, 1)
    state.budget_remaining_sec = 100
    db.commit()
    _run(remove_song_async(db, FakeRemoveClient(), event, song, "tok", actor=user))
    db.expire_all()
    row = db.get(Song, song.id)
    assert row is not None and row.removed_at is not None
    # budget refund still applied
    assert db.execute(select(UserEventState).where(UserEventState.event_id == event.id, UserEventState.user_id == user.id)).scalar_one().budget_remaining_sec == 100 + 60


def test_b4_remove_song_async_unplayed_hard_deletes(db, event, user):
    song = _song(db, event, "n" * 22, position=1, user_id=user.id)
    _run(remove_song_async(db, FakeRemoveClient(), event, song, "tok", actor=user))
    db.expire_all()
    assert db.get(Song, song.id) is None


# --- re-add ---


def test_b4_readd_song_charges_budget_and_reactivates(db, event, user):
    from app.models import EventConfig, UserEventState
    from app.services import budget

    config = db.get(EventConfig, event.id)
    song = _song(db, event, "q" * 22, position=5, user_id=None, duration_ms=120000, removed_at=utcnow_iso())
    other = _song(db, event, "o" * 22, position=1, duration_ms=1000)
    state = budget.ensure_state(db, event, config, user.id, 1)  # day-1 budget 600 s
    db.commit()
    before = state.budget_remaining_sec
    result = _run(readd_song(db, FakeRemoveClient(), event, config, song, "tok", user=user))
    db.expire_all()
    assert result.removed_at is None
    assert result.position_in_playlist == 2  # appended at the end of the active queue
    assert result.added_by_user_id == user.id
    assert db.execute(select(UserEventState).where(UserEventState.event_id == event.id, UserEventState.user_id == user.id)).scalar_one().budget_remaining_sec == before - 120
    # active positions renumbered without the removed row
    assert db.get(Song, other.id).position_in_playlist == 1


def test_b4_readd_song_duplicate_active_row_rejected(db, event, user):
    from app.models import EventConfig

    config = db.get(EventConfig, event.id)
    removed = _song(db, event, "d" * 22, position=9, removed_at=utcnow_iso())
    _song(db, event, "d" * 22, position=1)  # same track active again elsewhere
    db.commit()
    with pytest.raises(PlaylistError) as exc:
        _run(readd_song(db, FakeRemoveClient(), event, config, removed, "tok", user=user))
    assert exc.value.status == 422 and exc.value.code == "duplicate"


def test_b4_readd_privileged_no_budget(db, event):
    from app.models import EventConfig

    config = db.get(EventConfig, event.id)
    song = _song(db, event, "v" * 22, position=9, removed_at=utcnow_iso())
    db.commit()
    result = _run(readd_song(db, FakeRemoveClient(), event, config, song, "tok", user=None))
    db.expire_all()
    assert result.removed_at is None and result.added_by_user_id is None


# --- clear: removed rows deleted permanently ---


def test_b4_delete_removed_songs_removes_rows_history_and_recordings(db, event):
    removed = _song(db, event, "w" * 22, position=7, removed_at=utcnow_iso())
    active = _song(db, event, "k" * 22, position=1)
    db.add(PlayHistory(event_id=event.id, song_id=removed.id, spotify_track_id=removed.spotify_track_id,
                     started_at=utcnow_iso(), observed_via="daemon"))
    db.add(TrackWaveformRecording(event_id=event.id, spotify_track_id="w" * 22, seconds="{}", duration_ms=1000,
                                  status="complete", created_at=utcnow_iso(), updated_at=utcnow_iso()))
    db.commit()
    n = delete_removed_songs(db, event.id)
    db.commit()
    assert n == 1
    assert db.get(Song, removed.id) is None
    assert db.get(Song, active.id) is not None
    assert db.execute(select(PlayHistory.id).where(PlayHistory.song_id == removed.id)).first() is None
    assert db.execute(select(TrackWaveformRecording).where(TrackWaveformRecording.spotify_track_id == "w" * 22)).first() is None
