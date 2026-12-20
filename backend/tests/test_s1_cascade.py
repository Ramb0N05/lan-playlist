"""S1: ON DELETE CASCADE on play_history.song_id and play_confirmed_seconds.play_history_id
(model + table-rebuild migration); sync and remove_song_async hard-delete only songs
without play history, without partial plays and not currently playing - all other
removed songs keep removed_at plus their play rows; admin hard-delete endpoint.

Spotify is never called: the clients are fakes (S-03).
"""

import asyncio
import os
import sys
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select, text

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models import PlayConfirmedSecond, PlayHistory, Song, SongPlayCounter, TrackWaveformRecording  # noqa: E402
from app.services.play_counters import bump_counter  # noqa: E402
from app.services.playlist import hard_delete_song, remove_song_async, sync_playlist_from_spotify  # noqa: E402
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


def _song(db, event, tid, position=1, removed_at=None):
    s = Song(event_id=event.id, spotify_track_id=tid, title=f"Song {tid}", artist="Künstler", duration_ms=60000,
             added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)),
             position_in_playlist=position, removed_at=removed_at)
    db.add(s)
    db.commit()
    return s


def _history(db, event, song, with_seconds=True):
    ph = PlayHistory(event_id=event.id, song_id=song.id, spotify_track_id=song.spotify_track_id,
                     started_at=utcnow_iso(), observed_via="daemon")
    db.add(ph)
    db.flush()
    if with_seconds:
        db.add(PlayConfirmedSecond(play_history_id=ph.id, second=0))
        db.add(PlayConfirmedSecond(play_history_id=ph.id, second=1))
    db.commit()
    return ph


def _run(coro):
    return asyncio.run(coro)


def _sync(db, event, items):
    return _run(sync_playlist_from_spotify(db, FakeSyncClient(items), event, "tok"))


def _fk_on(db):
    """Enable FK enforcement on the shared in-memory connection (the app does this
    per connection in db.py; the plain test engine does not). Via a raw connection after
    commit - inside a session transaction the pragma would be a no-op."""
    db.commit()
    with db.get_bind().connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")


# --- sync: played song keeps history + confirmed seconds, unplayed hard-deletes ---


def test_s1_sync_played_song_keeps_history_and_confirmed_seconds(db, event):
    """S1 regression for the FK IntegrityError: a song with PlayHistory +
    PlayConfirmedSecond leaves the Spotify playlist -> removed_at only, all play rows
    stay, and the sync no longer deletes PlayHistory (that was the FK violation)."""
    _fk_on(db)
    played = _song(db, event, "p" * 22, position=1)
    ph = _history(db, event, played)
    bump_counter(db, event.id, "p" * 22, plays=1, partial_plays=0)
    db.commit()
    result = _sync(db, event, [_item("x" * 22)])
    assert result["removed"] == 1
    db.expire_all()
    row = db.get(Song, played.id)
    assert row is not None and row.removed_at is not None
    assert db.get(PlayHistory, ph.id) is not None
    assert db.execute(select(PlayConfirmedSecond).where(PlayConfirmedSecond.play_history_id == ph.id)).scalars().all() != []
    assert db.get(SongPlayCounter, (event.id, "p" * 22)).plays == 1


def test_s1_sync_unplayed_song_hard_deletes_without_fk_error(db, event):
    _fk_on(db)
    song = _song(db, event, "u" * 22, position=1)
    result = _sync(db, event, [_item("y" * 22)])
    assert result["removed"] == 1
    db.expire_all()
    assert db.get(Song, song.id) is None


def test_s1_sync_plays_only_counter_still_hard_deletes(db, event):
    """S1 backfill rest: counter with plays > 0 but partial_plays == 0 and no
    PlayHistory -> hard delete per the decided rule (CASCADE cleans up)."""
    _fk_on(db)
    song = _song(db, event, "b" * 22, position=1)
    bump_counter(db, event.id, "b" * 22, plays=2, partial_plays=0)
    db.commit()
    _sync(db, event, [_item("z" * 22)])
    db.expire_all()
    assert db.get(Song, song.id) is None


def test_s1_sync_partial_plays_marks_removed(db, event):
    _fk_on(db)
    song = _song(db, event, "c" * 22, position=1)
    bump_counter(db, event.id, "c" * 22, plays=0, partial_plays=1)
    db.commit()
    _sync(db, event, [_item("w" * 22)])
    db.expire_all()
    assert db.get(Song, song.id).removed_at is not None


def test_s1_sync_currently_playing_marks_removed(db, event):
    """S1: currently playing counts as a partial play -> never hard-deleted."""
    from app.models import PlaybackDevice
    from app.services.playback import hash_token

    import json

    _fk_on(db)
    song = _song(db, event, "t" * 22, position=1)
    device = PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(datetime.now(timezone.utc)),
                            spotify_process_status="running",
                            last_report_json=json.dumps({"playback": {"playing": True, "title": song.title, "artist": song.artist, "position_ms": 100}}),
                            restart_on_exit=1, listener_address="127.0.0.1:9753", created_at=to_iso(datetime.now(timezone.utc)))
    db.add(device)
    db.commit()
    _sync(db, event, [_item("v" * 22)])
    db.expire_all()
    assert db.get(Song, song.id).removed_at is not None


# --- remove_song_async: same rule ---


def test_s1_remove_song_async_with_confirmed_seconds_marks_removed(db, event, user):
    _fk_on(db)
    song = _song(db, event, "m" * 22, position=1)
    song.added_by_user_id = user.id
    ph = _history(db, event, song)
    db.commit()
    _run(remove_song_async(db, FakeRemoveClient(), event, song, "tok", actor=user))
    db.expire_all()
    row = db.get(Song, song.id)
    assert row is not None and row.removed_at is not None
    assert db.get(PlayHistory, ph.id) is not None
    assert db.execute(select(PlayConfirmedSecond).where(PlayConfirmedSecond.play_history_id == ph.id)).scalars().all() != []


def test_s1_remove_song_async_unplayed_hard_deletes(db, event, user):
    _fk_on(db)
    song = _song(db, event, "n" * 22, position=1)
    song.added_by_user_id = user.id
    db.commit()
    _run(remove_song_async(db, FakeRemoveClient(), event, song, "tok", actor=user))
    db.expire_all()
    assert db.get(Song, song.id) is None


# --- hard_delete_song (admin endpoint logic): CASCADE cleans play rows ---


def test_s1_hard_delete_song_cascades_history_and_recording(db, event):
    _fk_on(db)
    song = _song(db, event, "h" * 22, position=7, removed_at=utcnow_iso())
    ph = _history(db, event, song)
    db.add(TrackWaveformRecording(event_id=event.id, spotify_track_id="h" * 22, seconds="{}", duration_ms=1000,
                                  status="complete", created_at=utcnow_iso(), updated_at=utcnow_iso()))
    db.commit()
    hard_delete_song(db, event.id, song)
    db.commit()
    db.expire_all()
    assert db.get(Song, song.id) is None
    assert db.get(PlayHistory, ph.id) is None  # explicit delete
    assert db.execute(select(PlayConfirmedSecond).where(PlayConfirmedSecond.play_history_id == ph.id)).first() is None  # CASCADE
    assert db.execute(select(TrackWaveformRecording).where(TrackWaveformRecording.spotify_track_id == "h" * 22)).first() is None


def test_s1_song_delete_cascades_to_history_and_seconds(db, event):
    """S1 model-level CASCADE: deleting the Song row alone cleans both child tables."""
    _fk_on(db)
    song = _song(db, event, "k" * 22, position=1)
    ph = _history(db, event, song)
    ph_id = ph.id
    db.commit()
    db.delete(db.get(Song, song.id))
    db.commit()
    db.expire_all()
    assert db.execute(select(PlayHistory.id).where(PlayHistory.id == ph_id)).first() is None
    assert db.execute(select(PlayConfirmedSecond).where(PlayConfirmedSecond.play_history_id == ph_id)).first() is None


# --- admin hard-delete endpoint ---


def test_s1_admin_hard_delete_endpoint(db, event, user):
    from fastapi import HTTPException

    from app.routes.admin_playlist import admin_hard_delete_song

    active = _song(db, event, "a" * 22, position=1)
    removed = _song(db, event, "r" * 22, position=2, removed_at=utcnow_iso())
    ph = _history(db, event, removed)
    ph_id = ph.id
    db.commit()
    # active song -> 409
    with pytest.raises(HTTPException) as exc:
        _run(admin_hard_delete_song(active.id, db=db, actor=user))
    assert exc.value.status_code == 409
    # unknown song -> 404
    with pytest.raises(HTTPException) as exc:
        _run(admin_hard_delete_song(99999, db=db, actor=user))
    assert exc.value.status_code == 404
    # removed song -> deleted with its history
    result = _run(admin_hard_delete_song(removed.id, db=db, actor=user))
    assert result == {"ok": True}
    db.expire_all()
    assert db.get(Song, removed.id) is None
    assert db.execute(select(PlayHistory.id).where(PlayHistory.id == ph_id)).first() is None
    assert db.get(Song, active.id) is not None


# --- migration: table rebuild adds CASCADE to existing DBs, idempotent ---


def test_s1_migrate_rebuilds_cascade_fks(tmp_path):
    from sqlalchemy import event as sa_event
    from sqlalchemy.orm import sessionmaker

    import app.models  # noqa: F401  (register all models)
    from app.db import Base, _migrate
    from app.models import Event, EventConfig

    engine = create_engine(f"sqlite:///{tmp_path}/old.db", connect_args={"check_same_thread": False})

    @sa_event.listens_for(engine, "connect")
    def _fk_on_connect(dbapi_connection, _record):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    # downgrade the two tables to the pre-S1 schema (no ON DELETE CASCADE)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA foreign_keys=OFF"))
        conn.execute(text("DROP TABLE play_confirmed_seconds"))
        conn.execute(text(
            "CREATE TABLE play_confirmed_seconds ("
            "play_history_id INTEGER NOT NULL REFERENCES play_history(id), second INTEGER NOT NULL, "
            "PRIMARY KEY (play_history_id, second))"
        ))
        conn.execute(text("DROP TABLE play_history"))
        conn.execute(text(
            "CREATE TABLE play_history ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL REFERENCES events(id), "
            "song_id INTEGER NOT NULL REFERENCES songs(id), spotify_track_id TEXT NOT NULL, "
            "started_at TEXT NOT NULL, observed_via TEXT NOT NULL, rating TEXT, "
            "CONSTRAINT ck_play_history_via CHECK (observed_via IN ('web_api','daemon')))"
        ))
        conn.execute(text("PRAGMA foreign_keys=ON"))
        conn.commit()
    # seed an old-style DB with data in all three tables
    Session = sessionmaker(bind=engine)
    s = Session()
    now = datetime.now(timezone.utc)
    ev = Event(name="LAN Party", start_ts=to_iso(now), end_ts=to_iso(now), latest_add_time=None,
               active_playlist_id="pl1", status="active", location_lat=52.52, location_lng=13.405,
               timezone="Europe/Berlin", created_at=to_iso(now))
    s.add(ev)
    s.flush()
    s.add(EventConfig(event_id=ev.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8,
                      bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0,
                      budget_reset_mode="additive", sunrise_source="sunrise"))
    song = Song(event_id=ev.id, spotify_track_id="o" * 22, title="Alt", artist="Künstler", duration_ms=1000,
                added_by_user_id=None, added_at=to_iso(now), position_in_playlist=1)
    s.add(song)
    s.flush()
    ph = PlayHistory(event_id=ev.id, song_id=song.id, spotify_track_id="o" * 22, started_at=to_iso(now), observed_via="daemon")
    s.add(ph)
    s.flush()
    s.add(PlayConfirmedSecond(play_history_id=ph.id, second=3))
    s.commit()
    song_id, ph_id = song.id, ph.id
    s.close()

    _migrate(engine)  # first run: rebuilds both tables with CASCADE
    _migrate(engine)  # second run: idempotent, no rebuild needed

    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")  # verify connection: enforcement on
        fk_ph = {row[3]: str(row[6]).upper() for row in conn.execute(text("PRAGMA foreign_key_list(play_history)")).all()}
        fk_pcs = {row[3]: str(row[6]).upper() for row in conn.execute(text("PRAGMA foreign_key_list(play_confirmed_seconds)")).all()}
        assert fk_ph.get("song_id") == "CASCADE", fk_ph
        assert fk_pcs.get("play_history_id") == "CASCADE", fk_pcs
        # data survived the rebuild
        assert conn.execute(text("SELECT COUNT(*) FROM play_history")).scalar_one() == 1
        assert conn.execute(text("SELECT COUNT(*) FROM play_confirmed_seconds")).scalar_one() == 1
        # CASCADE actually fires on song delete
        conn.execute(text("DELETE FROM songs WHERE id = :sid"), {"sid": song_id})
        conn.commit()
        assert conn.execute(text("SELECT COUNT(*) FROM play_history WHERE id = :id"), {"id": ph_id}).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM play_confirmed_seconds WHERE play_history_id = :id"), {"id": ph_id}).scalar_one() == 0
    engine.dispose()
