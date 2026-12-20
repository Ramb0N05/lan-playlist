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

from .matching import *  # sibling (split module)
from .tokens import *  # sibling (split module)
from .matching import _norm_text  # sibling private name (split module)
from .matching import _artist_chain  # sibling private name (split module)
from .matching import _artist_matches  # sibling private name (split module)
from .tokens import _token_cipher_key  # sibling private name (split module)
from .tokens import _xor_crypt  # sibling private name (split module)
from .tokens import _xor_decrypt  # sibling private name (split module)
from .tokens import _runtime_tokens  # sibling private name (split module)

def build_current_playback_state(db: Session, now=None) -> dict:
    """Merge the two playback sources (PLA-020): a fresh daemon report wins, otherwise
    the watchdog snapshot (web API) is the fallback. Never calls the Spotify API."""
    from datetime import datetime, timezone

    now = now or datetime.now(timezone.utc)
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    watchdog_raw = db.get(AppSetting, "watchdog_last")
    watchdog = json.loads(watchdog_raw.value) if watchdog_raw else {}
    device = db.execute(select(PlaybackDevice)).scalars().first()
    threshold = daemon_freshness_threshold_sec()
    daemon_playback = None
    daemon_stale = False
    observed_at = None
    if device is not None and device.last_seen and device.last_report_json:
        try:
            report = json.loads(device.last_report_json)
        except Exception:
            report = {}
        playback = report.get("playback") or {}
        age = (now - parse_iso(device.last_seen)).total_seconds()
        if playback.get("title") and age <= threshold:
            daemon_playback = playback
            observed_at = device.last_seen
        elif playback.get("title"):
            daemon_stale = True
    if daemon_playback is not None:
        song = match_daemon_track(
            db, event.id if event else None, daemon_playback.get("title"), daemon_playback.get("artist"), watchdog.get("current_track")
        )
        track_id = song.spotify_track_id if song else None
        wd_track = watchdog.get("current_track")
        wd_ts = watchdog.get("ts")
        wd_fresh = False
        if wd_track and wd_ts:
            try:
                wd_fresh = (now - parse_iso(wd_ts)).total_seconds() <= threshold
            except Exception:
                wd_fresh = False
        if track_id is None:
            # D-459/D-479: the daemon report carries no track id - adopt the watchdog
            # snapshot's current_track when its normalized title/artist match the daemon
            # report (no queue highlight: song_id stays None). The title/artist match is
            # the guard, so the adoption no longer requires a fresh snapshot (wd_fresh):
            # the watchdog only ticks every 60 s and the identity/cover of an unknown
            # track must survive beyond the freshness window
            if (
                wd_track
                and _norm_text(watchdog.get("current_title")) == _norm_text(daemon_playback.get("title"))
                # D-466: the snapshot carries the full artist chain, the daemon only the
                # first artist - match the daemon artist against the snapshot's chain
                and _artist_matches(watchdog.get("current_artist"), daemon_playback.get("artist"))
            ):
                track_id = wd_track
        if track_id is None:
            # D-479: additional DB-only stage - resolve the daemon report's title/artist
            # against the TrackCache (filled by the watchdog's get_track fallback), so
            # identity, duration and cover of an unknown track also resolve when the
            # snapshot carries a different/stale track
            cache_match = match_cache_track(db, daemon_playback.get("title"), daemon_playback.get("artist"), wd_track)
            if cache_match is not None:
                track_id = cache_match.spotify_track_id
        cache = db.get(TrackCache, track_id) if track_id else None
        # D-466: per-field fallback chain DB -> watchdog snapshot (same track, fresh) ->
        # daemon report: the Song row / TrackCache carry the full artist chain, the daemon
        # report only the first artist; the watchdog snapshot's current_title/current_artist
        # (full chain) complete the daemon fields on the next tick
        wd_same = bool(track_id) and wd_track == track_id and wd_fresh
        db_title = song.title if song is not None else (cache.title if cache is not None else None)
        db_artist = song.artist if song is not None else (cache.artist if cache is not None else None)
        title = db_title or (watchdog.get("current_title") if wd_same else None) or daemon_playback.get("title")
        artist = db_artist or (watchdog.get("current_artist") if wd_same else None) or daemon_playback.get("artist")
        # MOD-353: duration fallback chain for the daemon source: Song row -> TrackCache
        # -> daemon report (mpris:length via get_state duration_ms)
        if song is not None:
            duration_ms = song.duration_ms
        elif cache is not None:
            duration_ms = cache.duration_ms
        else:
            duration_ms = daemon_playback.get("duration_ms")
        # D-449: the watchdog payload covers fill only when the DB has no cover for this
        # track (existing DB values win); only when it is the same track as the snapshot's
        cover_url = cache.cover_url if cache else None
        cover_url_300 = cache.cover_url_300 if cache else None
        if track_id and watchdog.get("current_track") == track_id:
            cover_url = cover_url or watchdog.get("current_cover_url")
            cover_url_300 = cover_url_300 or watchdog.get("current_cover_url_300")
        from ..playlist import large_cover_url
        return {
            "track_id": track_id,
            "title": title,
            "artist": artist,
            "duration_ms": duration_ms,
            "position": song.position_in_playlist if song else 0,
            "added_by_user_id": song.added_by_user_id if song else None,
            "cover_url": cover_url,
            "cover_url_300": cover_url_300,  # block 6 + D-449 fallback
            "cover_url_large": large_cover_url(cache),  # D-513: smallest source > 300 px (usually 640x640)
            "song_id": song.id if song else None,  # MOD-385: matched Song row for the queue highlight
            "position_ms": daemon_playback.get("position_ms"),
            "is_playing": bool(daemon_playback.get("playing")),
            "paused": not daemon_playback.get("playing"),
            "observed_at": observed_at,
            "source": "daemon",
            "stale": False,
        }
    track_id = watchdog.get("current_track")
    resolved = resolve_track_db(db, track_id)
    # D-449: web_api source - the watchdog payload covers fill only when neither the
    # resolved row nor the TrackCache has a cover for this track (existing DB values win)
    cache = db.get(TrackCache, track_id) if track_id else None
    cover_url = (resolved["cover_url"] if resolved else None) or (cache.cover_url if cache else None) or watchdog.get("current_cover_url")
    cover_url_300 = (resolved.get("cover_url_300") if resolved else None) or (cache.cover_url_300 if cache else None) or watchdog.get("current_cover_url_300")
    from ..playlist import large_cover_url
    return {
        "track_id": track_id if resolved else None,
        "title": resolved["title"] if resolved else None,
        "artist": resolved["artist"] if resolved else None,
        "duration_ms": resolved["duration_ms"] if resolved else None,
        "position": resolved["position"] if resolved else 0,
        "added_by_user_id": resolved["added_by_user_id"] if resolved else None,
        "cover_url": cover_url,
        "cover_url_300": cover_url_300,  # block 6 + D-449 fallback
        "cover_url_large": large_cover_url(cache),  # D-513
        "song_id": resolved["song_id"] if resolved else None,  # MOD-385: from resolve_track_db
        "position_ms": watchdog.get("progress_ms", 0),
        "is_playing": bool(watchdog.get("playing")),
        "paused": bool(watchdog.get("paused")),
        "observed_at": watchdog.get("ts"),
        "source": "web_api",
        "stale": daemon_stale,
    }


async def backfill_cover_300(db: Session, track_ids) -> None:
    """B4: lazy backfill of TrackCache.cover_url_300 for rows that are still NULL.

    Per affected track exactly one get_track, then the cache row is updated, so the
    next read serves the 300px variant from the DB. Quota- and throttle-aware because
    the call goes through SpotifyClient (quota cooldowns + family rate limiter); on the
    first blocked/failed call the backfill stops and the next read retries - no bulk
    refetch storm. Never calls the API without a token and never raises.
    """
    from ...models import TrackCache

    ids = [t for t in dict.fromkeys(track_ids) if t]
    if not ids:
        return
    rows = db.execute(
        select(TrackCache).where(TrackCache.spotify_track_id.in_(ids), TrackCache.cover_url_300.is_(None))
    ).scalars().all()
    if not rows:
        return
    token = await get_valid_token(db, "admin")
    if not token:
        return
    from ...spotify.client import SpotifyClient
    from ..playlist import pick_cover_300

    client = SpotifyClient()
    for row in rows:
        try:
            data = await client.get_track(row.spotify_track_id, token)
        except Exception:
            return  # quota/throttle/network failure: stop, the next read retries
        url = pick_cover_300((data.get("album") or {}).get("images") or [])
        if url:
            row.cover_url_300 = url
            db.commit()


async def backfill_cover_urls(db: Session, track_ids) -> None:
    """D-513: lazy backfill of TrackCache.cover_urls (all album images as JSON) for rows
    that are still NULL - same pattern as the B4 backfill_cover_300: per affected track
    exactly one get_track, quota-/throttle-aware via SpotifyClient, stop on the first
    blocked/failed call so there is no bulk refetch storm; never raises."""
    from ...models import TrackCache

    ids = [t for t in dict.fromkeys(track_ids) if t]
    if not ids:
        return
    rows = db.execute(
        select(TrackCache).where(TrackCache.spotify_track_id.in_(ids), TrackCache.cover_urls.is_(None))
    ).scalars().all()
    if not rows:
        return
    token = await get_valid_token(db, "admin")
    if not token:
        return
    from ...spotify.client import SpotifyClient
    from ..playlist import serialize_cover_urls

    client = SpotifyClient()
    for row in rows:
        try:
            data = await client.get_track(row.spotify_track_id, token)
        except Exception:
            return  # quota/throttle/network failure: stop, the next read retries
        raw = serialize_cover_urls((data.get("album") or {}).get("images") or [])
        if raw:
            row.cover_urls = raw
            db.commit()


TRACK_KEY_FORBIDDEN = -1


async def backfill_audio_features(db: Session, track_ids) -> None:
    """D-515: lazy backfill of TrackCache.track_key/track_mode (from GET
    /v1/audio-features/{id}) for rows still NULL - same B4 pattern as the cover
    backfills: one call per affected track, quota-/throttle-aware, stop on the first
    failure. A permanent 403 (ForbiddenError, endpoint closed for non-grandfathered
    apps since 27.11.2024) is stored as the sentinel -1 per the D-469 pattern (counted in
    metrics by _request, logged once, no crash, no spam) - then simply no display.
    Never raises."""
    from ...models import TrackCache
    from ...spotify.client import ForbiddenError

    ids = [t for t in dict.fromkeys(track_ids) if t]
    if not ids:
        return
    rows = db.execute(
        select(TrackCache).where(TrackCache.spotify_track_id.in_(ids), TrackCache.track_key.is_(None))
    ).scalars().all()
    if not rows:
        return
    token = await get_valid_token(db, "admin")
    if not token:
        return
    from ...spotify.client import SpotifyClient

    client = SpotifyClient()
    for row in rows:
        try:
            data = await client.get_audio_features(row.spotify_track_id, token)
        except ForbiddenError:
            row.track_key = TRACK_KEY_FORBIDDEN
            row.track_mode = None
            db.commit()
            continue
        except Exception:
            return  # quota/throttle/network failure: stop, the next read retries
        key = data.get("key")
        mode = data.get("mode")
        if isinstance(key, int) and 0 <= key <= 11 and isinstance(mode, int) and mode in (0, 1):
            row.track_key = key
            row.track_mode = mode
            db.commit()


def track_key_of(cache) -> dict | None:
    """D-515: {key, mode} of a TrackCache row, None when unknown or forbidden (-1)."""
    if cache is None or cache.track_key is None or cache.track_key < 0:
        return None
    if cache.track_mode not in (0, 1):
        return None
    return {"key": int(cache.track_key), "mode": int(cache.track_mode)}


async def resolve_current_track(db: Session, track_id: str | None) -> dict | None:
    """Resolve a track id to display metadata, identical for monitoring and public status.

    Fallback chain: Song row -> TrackCache -> Spotify API get_track (cache upsert) (ANF-032).
    """
    if not track_id:
        return None
    from ...models import Song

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
        }
    cache = db.get(TrackCache, track_id)
    if cache is None:
        token = await get_valid_token(db, "admin")
        if token:
            try:
                from ...spotify.client import SpotifyClient

                data = await SpotifyClient().get_track(track_id, token)
                images = (data.get("album") or {}).get("images") or []
                from ..playlist import pick_cover_300, serialize_cover_urls

                cache = TrackCache(
                    spotify_track_id=track_id,
                    title=data["name"],
                    artist=", ".join(a["name"] for a in data.get("artists", [])),
                    duration_ms=data.get("duration_ms", 0),
                    cover_url=images[-1]["url"] if images else None,
                    cover_url_300=pick_cover_300(images),
                    cover_urls=serialize_cover_urls(images),  # D-513: all album images
                    fetched_at=utcnow_iso(),
                )
                db.add(cache)
                db.commit()
            except Exception:
                pass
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
    }


def _track_in_event_queue(db: Session, state: dict) -> bool:
    """MOD-355: is the currently playing track part of the active event's queue?

    Match by spotify track id first, then by normalized title/artist (daemon
    reports carry no track id). False means: manually queued outside the event
    queue (e.g. via the Spotify client directly).
    """
    if not state.get("title"):
        return False
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    if event is None:
        return False
    track_id = state.get("track_id")
    if track_id:
        song = db.execute(select(Song).where(Song.event_id == event.id, Song.spotify_track_id == track_id)).scalar_one_or_none()
        if song is not None:
            return True
    songs = db.execute(select(Song).where(Song.event_id == event.id)).scalars().all()
    return any(
        _norm_text(s.title) == _norm_text(state.get("title")) and _artist_matches(s.artist, state.get("artist"))
        for s in songs
    )


def _event_song_by_track_id(db: Session, event_id: int, track_id: str | None) -> Song | None:
    if not track_id:
        return None
    return db.execute(select(Song).where(Song.event_id == event_id, Song.spotify_track_id == track_id)).scalar_one_or_none()


def compute_queue_state(db: Session, state: dict, watchdog: dict | None = None) -> str:
    """MOD-364/MOD-375/MOD-378: four-state queue classification of the current track.
    Decision tree, first hit wins:
      1. state.track_id in the event's Song table -> ok
      2. watchdog.current_track in the event's Song table -> ok
      3. normalized title/artist match -> ok
      4. context_uri present and != the event playlist URI -> foreign_playlist
      5. context_uri == the event playlist URI and no match above -> manual_queue,
         but only when the event queue has at least one Song row; with an empty
         queue the result is "unknown" (an empty queue means the sync did not run
         yet - "manual_queue" would be misleading)
      6. otherwise -> unknown
    The playlist URI is built via parse_playlist_id, so active_playlist_id works
    as a bare id, a full link or a spotify: URI. The hint texts are unchanged.
    """
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    if event is None or not state.get("title"):
        return "unknown"
    try:
        playlist_id = parse_playlist_id(event.active_playlist_id)
    except Exception:
        playlist_id = (event.active_playlist_id or "").strip()
    playlist_uri = f"spotify:playlist:{playlist_id}"
    watchdog = watchdog or {}
    context_uri = watchdog.get("context_uri")
    if _event_song_by_track_id(db, event.id, state.get("track_id")) is not None:
        return "ok"
    if _event_song_by_track_id(db, event.id, watchdog.get("current_track")) is not None:
        return "ok"
    if _track_in_event_queue(db, state):
        return "ok"
    if context_uri is not None and context_uri != playlist_uri:
        return "foreign_playlist"
    if context_uri == playlist_uri:
        # MOD-378: manual_queue only with a non-empty event queue, else unknown
        has_songs = db.execute(select(Song.id).where(Song.event_id == event.id)).first() is not None
        return "manual_queue" if has_songs else "unknown"
    return "unknown"


async def get_monitoring_status(db: Session, now=None) -> dict:
    """Crossed watchdog signals for the monitoring view (ANF-076, ANF-110)."""
    from datetime import datetime, timezone

    now = now or datetime.now(timezone.utc)
    watchdog_raw = db.get(AppSetting, "watchdog_last")
    watchdog = json.loads(watchdog_raw.value) if watchdog_raw else {"warnings": []}
    devices = db.execute(select(PlaybackDevice)).scalars().all()
    device_info = []
    for d in devices:
        report = json.loads(d.last_report_json) if d.last_report_json else {}
        device_info.append({
            "id": d.id,
            "name": d.name,
            "last_seen": d.last_seen,
            "spotify_process_status": d.spotify_process_status,
            "listener_address": d.listener_address,
            "audio_devices": report.get("audio_devices", []),
            "default_device": report.get("default_device"),
        })
    accounts = {}
    for acc in db.execute(select(SpotifyAccount)).scalars().all():
        accounts[acc.account] = {
            "authorized_at": acc.authorized_at,
            "expires_at": acc.expires_at,
            "has_refresh_token": bool(acc.refresh_token),
            "scopes": acc.scopes,
        }
    # MOD-010: current song comes from the merged playback state (daemon primary,
    # web_api fallback), not from the watchdog snapshot alone (DB-only, no Spotify API)
    state = build_current_playback_state(db, now)
    queue_state = compute_queue_state(db, state, watchdog)  # MOD-364: tri-state queue classification
    all_users = db.execute(select(User)).scalars().all()
    users = {u.id: display_name_of(u) for u in all_users}
    # D-458: role fields for the song detail dialog opened from the large monitoring cover
    from ...models import Role

    roles_map = {u.id: u.role for u in all_users}
    role_display_names = {r.name: r.display_name for r in db.execute(select(Role)).scalars().all()}
    default_role = db.execute(select(Role).where(Role.is_default == 1)).scalar_one_or_none()
    default_role_name = default_role.name if default_role else "user"
    auto_disable = db.get(AppSetting, "auto_disable_shuffle")  # D-103: global watchdog flag
    from ..volume import get_volume_channel  # lazy: services.volume imports the action helpers from this module
    # D-102: client shuffle/loop from both sources, DB-only. Web API repeat_state
    # ("off"|"track"|"context") is mapped to the loop vocabulary ("off"|"track"|"playlist");
    # the daemon reports MPRIS Shuffle/LoopStatus already mapped. Fresh daemon report
    # only; otherwise the daemon side stays null.
    daemon_playback = None
    device = db.execute(select(PlaybackDevice)).scalars().first()
    if device is not None and device.last_seen and device.last_report_json:
        try:
            report = json.loads(device.last_report_json)
        except Exception:
            report = {}
        playback = report.get("playback") or {}
        age = (now - parse_iso(device.last_seen)).total_seconds()
        # B5: a fresh daemon report is the primary source for shuffle/loop even when no
        # title is playing; the Web API side stays the fallback (frontend merges daemon first)
        if age <= daemon_freshness_threshold_sec():
            daemon_playback = playback
    repeat_map = {"off": "off", "track": "track", "context": "playlist"}
    repeat_state = watchdog.get("repeat_state")
    # D-443: the monitoring page shows the same reset line as the public page
    active_event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    event_cfg = db.get(EventConfig, active_event.id) if active_event else None
    from ..budget import next_sunrise_ts

    return {
        "next_reset_ts": next_sunrise_ts(db, active_event.id) if active_event else None,  # D-443
        "sunrise_source": event_cfg.sunrise_source if event_cfg else None,  # D-443: reset mode for the label
        "watchdog": watchdog,
        "shuffle_loop": {
            "web_api": {
                "shuffle": watchdog.get("shuffle_state"),
                "loop": repeat_map.get(repeat_state) if repeat_state else None,
            },
            "daemon": {
                "shuffle": daemon_playback.get("shuffle") if daemon_playback else None,
                "loop": daemon_playback.get("loop") if daemon_playback else None,
            },
        },
        "current_track": {
            "title": state["title"],
            "artist": state["artist"],
            "id": state["track_id"] or watchdog.get("current_track"),
            "source": state["source"],
            "observed_at": state["observed_at"],
            "position_ms": state["position_ms"],
            "duration_ms": state["duration_ms"],  # MOD-354: position display "m:ss von m:ss"
            "is_playing": state["is_playing"],
            "in_queue": queue_state == "ok",  # MOD-355: manual queue detection (kept, derived from MOD-364)
            "queue_state": queue_state,  # MOD-364: ok | foreign_playlist | manual_queue | unknown
            "added_by": users.get(state["added_by_user_id"]) if state["added_by_user_id"] else None,  # MOD-365: display name like the public page
            "cover_url": state["cover_url"],  # block 6: large cover on the monitoring card
            "cover_url_300": state.get("cover_url_300"),  # block 6
            "cover_url_large": state.get("cover_url_large"),  # D-513: large source for the monitoring cover
            # D-458: fields for the song detail dialog (DB-only, additive)
            "song_id": state["song_id"],
            "position": state["position"],
            "privileged": state["song_id"] is not None and state["added_by_user_id"] is None,
            "added_by_role": roles_map.get(state["added_by_user_id"]) if state["added_by_user_id"] else None,
            "added_by_role_display_name": role_display_names.get(roles_map.get(state["added_by_user_id"])) if state["added_by_user_id"] else None,
            "default_role": default_role_name,
        },
        "devices": device_info,
        "spotify_accounts": accounts,
        "auto_disable_shuffle": bool(auto_disable and auto_disable.value == "1"),  # D-103
        "volume_channel": get_volume_channel(db),  # global volume channel for all volume set operations
        "server_time": utcnow_iso(),
    }

