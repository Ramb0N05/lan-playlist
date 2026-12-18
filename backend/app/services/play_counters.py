"""D-457: persistent per-track play counters (song_play_counters).

Counter updates happen at the natural hook (record_daemon_play_seconds): after the
credit, the current PlayHistory row is evaluated and its rating-state transitions are
applied exactly once (unrated -> partial: partial_plays + 1; unrated or partial ->
full: plays + 1 and partial_plays - 1 when previously partial). The rating state is
persisted on the PlayHistory row itself, so restarts and the startup backfill never
double-count. The playlist sync keeps deleting play_history rows of removed songs
but never touches counter rows, so counters survive the whole event.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import PlayHistory, Song, SongPlayCounter, TrackCache


def _refresh_last_known(db: Session, counter: SongPlayCounter) -> None:
    """Keep the last known display values (title/artist/position) on the counter so
    tracks that left the queue still list with their last known title/position."""
    song = db.execute(
        select(Song).where(Song.event_id == counter.event_id, Song.spotify_track_id == counter.spotify_track_id)
    ).scalar_one_or_none()
    if song is not None:
        counter.last_title = song.title
        counter.last_artist = song.artist
        counter.last_position = song.position_in_playlist
        return
    cache = db.get(TrackCache, counter.spotify_track_id)
    if cache is not None:
        counter.last_title = counter.last_title or cache.title
        counter.last_artist = counter.last_artist or cache.artist


def bump_counter(db: Session, event_id: int, spotify_track_id: str, *, plays: int = 0, partial_plays: int = 0) -> SongPlayCounter:
    """Upsert one counter row and apply the deltas (deltas may be negative)."""
    counter = db.get(SongPlayCounter, (event_id, spotify_track_id))
    if counter is None:
        counter = SongPlayCounter(event_id=event_id, spotify_track_id=spotify_track_id, plays=0, partial_plays=0)
        db.add(counter)
    counter.plays = max(0, counter.plays + plays)
    counter.partial_plays = max(0, counter.partial_plays + partial_plays)
    _refresh_last_known(db, counter)
    db.flush()
    return counter


def evaluate_play_history_row(db: Session, ph: PlayHistory, duration_ms: int) -> None:
    """Evaluate one PlayHistory row with the shared rating logic (play_confirmation)
    and apply the state transition to the counters exactly once via the persisted
    rating state on the row."""
    from ..scheduler.jobs import play_confirmation

    _, is_full, is_partial = play_confirmation(db, ph.id, duration_ms)
    if ph.rating == "full":
        return  # already rated full: never count twice
    if is_full:
        bump_counter(
            db, ph.event_id, ph.spotify_track_id,
            plays=1,
            partial_plays=-1 if ph.rating == "partial" else 0,
        )
        ph.rating = "full"
    elif is_partial and ph.rating is None:
        bump_counter(db, ph.event_id, ph.spotify_track_id, partial_plays=1)
        ph.rating = "partial"
    # unrated with zero confirmed seconds, or partial staying partial: no transition
    db.flush()


def song_duration_ms(db: Session, event_id: int, spotify_track_id: str) -> int:
    """Duration for the rating logic: Song row first, then TrackCache (DB-only)."""
    song = db.execute(
        select(Song).where(Song.event_id == event_id, Song.spotify_track_id == spotify_track_id)
    ).scalar_one_or_none()
    if song is not None and song.duration_ms:
        return song.duration_ms
    cache = db.get(TrackCache, spotify_track_id)
    return cache.duration_ms if cache is not None else 0


def clear_play_counters(db: Session, event_id: int) -> int:
    """D-601: reset ALL play counter rows of the event to plays = 0 and partial_plays = 0
    (full plays and partial plays in one step). Returns the number of affected rows."""
    rows = db.execute(select(SongPlayCounter).where(SongPlayCounter.event_id == event_id)).scalars().all()
    for counter in rows:
        counter.plays = 0
        counter.partial_plays = 0
    db.flush()
    return len(rows)


def backfill_play_counters(db: Session) -> int:
    """Startup backfill: rate every not-yet-rated PlayHistory row (same rating logic
    as play_confirmation) and apply its transition to the counters. Idempotent via
    the persisted rating state - a second run finds nothing to do."""
    unrated = db.execute(select(PlayHistory).where(PlayHistory.rating.is_(None))).scalars().all()
    for ph in unrated:
        evaluate_play_history_row(db, ph, song_duration_ms(db, ph.event_id, ph.spotify_track_id))
    db.commit()
    return len(unrated)
