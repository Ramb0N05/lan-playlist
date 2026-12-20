"""Playback control: Web API channel and Daemon channel (ANF-076..079, ANF-106, ANF-109)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import AppSetting, Event, EventConfig, PlaybackDevice, Song, SpotifyAccount, TrackCache, User, display_name_of
from ...spotify.links import parse_playlist_id
from ...timeutil import parse_iso, utcnow_iso
from .. import audit


def _norm_text(value) -> str:
    return " ".join(str(value or "").lower().split())


def _artist_chain(artist) -> list[str]:
    return [_norm_text(a) for a in str(artist or "").split(",") if _norm_text(a)]


def _artist_matches(song_artist, reported_artist) -> bool:
    """MOD-364: tolerate artist chains - the daemon reports only the first artist
    while Song.artist holds the full chain; match on equality, chain membership or
    first-artist equality."""
    a = _norm_text(song_artist)
    b = _norm_text(reported_artist)
    if not a or not b:
        return False
    if a == b:
        return True
    chain = _artist_chain(song_artist)
    return b in chain or (bool(chain) and b == chain[0])


def match_daemon_track(db: Session, event_id: int | None, title, artist, watchdog_track_id: str | None = None) -> Song | None:
    """Assign a daemon report (title/artist, no Spotify id) to a song of the active event.

    Exactly one normalized match -> that song; multiple matches -> prefer the one whose
    spotify_track_id equals watchdog_last.current_track, else the lowest playlist
    position; no match -> None (no queue entry highlighted).
    """
    if event_id is None:
        return None
    songs = db.execute(select(Song).where(Song.event_id == event_id)).scalars().all()
    matches = [s for s in songs if _norm_text(s.title) == _norm_text(title) and _artist_matches(s.artist, artist)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        for s in matches:
            if watchdog_track_id and s.spotify_track_id == watchdog_track_id:
                return s
        return min(matches, key=lambda s: (s.position_in_playlist, s.id))
    return None


def match_cache_track(db: Session, title, artist, watchdog_track_id: str | None = None) -> TrackCache | None:
    """D-479: DB-only title/artist resolution against the TrackCache for daemon
    reports of tracks outside the event queue (the cache rows for such tracks are
    filled by the watchdog's get_track fallback, D-459). Exactly one normalized
    match -> that row; multiple matches -> prefer watchdog_track_id, else None
    (ambiguous). Never calls the Spotify API."""
    if not title or not artist:
        return None
    rows = db.execute(select(TrackCache)).scalars().all()
    matches = [r for r in rows if _norm_text(r.title) == _norm_text(title) and _artist_matches(r.artist, artist)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1 and watchdog_track_id:
        for r in matches:
            if r.spotify_track_id == watchdog_track_id:
                return r
    return None


def resolve_track_db(db: Session, track_id: str | None) -> dict | None:
    """DB-only track resolution (Song -> TrackCache); never calls the Spotify API."""
    if not track_id:
        return None
    song = db.execute(select(Song).where(Song.spotify_track_id == track_id)).scalars().first()
    if song is not None:
        return {
            "title": song.title,
            "artist": song.artist,
            "spotify_track_id": song.spotify_track_id,
            "duration_ms": song.duration_ms,
            "position": song.position_in_playlist,
            "added_by_user_id": song.added_by_user_id,
            "cover_url": None,
            "cover_url_300": None,
            "song_id": song.id,  # MOD-385: internal Song id for the queue highlight
        }
    cache = db.get(TrackCache, track_id)
    if cache is None:
        return None
    return {
        "title": cache.title,
        "artist": cache.artist,
        "spotify_track_id": cache.spotify_track_id,
        "duration_ms": cache.duration_ms,
        "position": 0,
        "added_by_user_id": None,
        "cover_url": cache.cover_url,
        "cover_url_300": cache.cover_url_300,
        "song_id": None,  # MOD-385: no Song row -> no queue highlight possible
    }

