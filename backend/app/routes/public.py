"""Public read-only endpoints (ANF-050, ANF-051, ANF-053, ANF-054). Always reachable, no session."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import AppSetting, Event, Role, Song, TrackCache, User, display_name_of
from ..services import budget, stats
from ..spotify.links import LinkParseError, parse_playlist_id

router = APIRouter(prefix="/api/public", tags=["public"])


def _active_event(db: Session) -> Event | None:
    return db.execute(select(Event).where(Event.status == "active")).scalars().first()


def _reset_mode_label(cfg) -> str:
    from ..services.reset_time import DEFAULT_RESET_MODE, RESET_MODE_LABELS

    mode = cfg.sunrise_source if cfg else DEFAULT_RESET_MODE
    return RESET_MODE_LABELS.get(mode, RESET_MODE_LABELS[DEFAULT_RESET_MODE])


@router.get("/status")
async def public_status(db: Session = Depends(get_db)):
    event = _active_event(db)
    if event is None:
        from ..version import get_version

        return {"event": None, "current": None, "queue": [], "total_duration_ms": 0, "next_reset_ts": None, "playlist_url": None, "server_version": get_version()}
    songs = db.execute(
        select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist, Song.id)
    ).scalars().all()
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    roles_map = {u.id: u.role for u in db.execute(select(User)).scalars().all()}
    # B3: display names per internal role name (badges show these, never the internal name)
    role_display_names = {r.name: r.display_name for r in db.execute(select(Role)).scalars().all()}
    try:
        default_role = db.execute(select(Role).where(Role.is_default == 1)).scalar_one_or_none()
        default_role_name = default_role.name if default_role else "user"
    except Exception:
        default_role_name = "user"
    # keep positions consistent on read
    from ..services.playlist import renumber_positions

    renumber_positions(db, event.id)
    db.commit()
    cfg = db.get(__import__("app.models", fromlist=["EventConfig"]).EventConfig, event.id)
    watchdog_raw = db.get(AppSetting, "watchdog_last")
    watchdog = json.loads(watchdog_raw.value) if watchdog_raw else {}
    # merged playback state (daemon primary, watchdog fallback); DB-only, never calls the Spotify API
    from ..services.playback import backfill_cover_300, build_current_playback_state

    playback_state = build_current_playback_state(db)
    # B4: lazy backfill of cover_url_300 for cache rows still NULL (one get_track per
    # affected track, quota/throttle-aware, mocked in tests); afterwards read the caches
    await backfill_cover_300(db, [s.spotify_track_id for s in songs] + [playback_state.get("track_id")])
    # MOD-383: full cache map for covers and the DB-only display fallback
    caches = {c.spotify_track_id: c for c in db.execute(select(TrackCache)).scalars().all()}
    covers = {tid: c.cover_url for tid, c in caches.items()}
    covers_300 = {tid: c.cover_url_300 for tid, c in caches.items()}
    from ..services.playback import compute_queue_state

    current = None
    if playback_state["title"]:
        track_id = playback_state["track_id"]
        duration_ms = playback_state["duration_ms"]
        if duration_ms is None and track_id:
            # MOD-353: last fallback of the duration chain - Song -> TrackCache are
            # already tried inside build_current_playback_state; on a cache miss exactly
            # one Spotify get_track happens here, then the value comes from the cache
            # (NFR-005: the 5 s status poll never repeats the API call)
            from ..services.playback import resolve_current_track

            resolved = await resolve_current_track(db, track_id)
            if resolved is not None:
                duration_ms = resolved["duration_ms"]
        current = {
            "title": playback_state["title"],
            "artist": playback_state["artist"],
            "spotify_track_id": track_id,
            "song_id": playback_state["song_id"],  # MOD-385: internal Song id for the queue highlight
            "position": playback_state["position"],
            "duration_ms": duration_ms or 0,
            "added_by": users.get(playback_state["added_by_user_id"]) if playback_state["added_by_user_id"] else None,
            "progress_ms": playback_state["position_ms"] or 0,
            "position_ms": playback_state["position_ms"],
            "is_playing": playback_state["is_playing"],
            "paused": playback_state["paused"],
            "observed_at": playback_state["observed_at"],
            "source": playback_state["source"],
            "track_id": track_id,
            "cover_url": (covers.get(track_id) if track_id else None) or playback_state["cover_url"],
            "cover_url_300": (covers_300.get(track_id) if track_id else None) or playback_state.get("cover_url_300"),  # block 6
            "queue_state": compute_queue_state(db, playback_state, watchdog),  # MOD-364: identical classification as monitoring
        }
    from ..services.playlist import song_display_fields

    queue = []
    for s in songs:
        # MOD-383: display fallback chain - Song values, else TrackCache, else the track id
        title, artist, duration_ms = song_display_fields(s, caches.get(s.spotify_track_id))
        queue.append({
            "position": s.position_in_playlist,
            "title": title,
            "artist": artist,
            "duration_ms": duration_ms,
            "spotify_track_id": s.spotify_track_id,
            "song_id": s.id,  # MOD-385
            "added_by": users.get(s.added_by_user_id) if s.added_by_user_id else None,
            "added_by_role": roles_map.get(s.added_by_user_id) if s.added_by_user_id else None,
            "added_by_role_display_name": role_display_names.get(roles_map[s.added_by_user_id]) if s.added_by_user_id and s.added_by_user_id in roles_map else None,  # B3
            "privileged": s.added_by_user_id is None,
            "added_at": s.added_at,  # B1: timestamp of the add, shown on the public queue
            "cover_url": covers.get(s.spotify_track_id),
        })
    from ..version import get_version

    next_reset = budget.next_sunrise_ts(db, event.id)
    try:
        playlist_id = parse_playlist_id(event.active_playlist_id)
    except LinkParseError:
        playlist_id = event.active_playlist_id
    return {
        "event": {"id": event.id, "name": event.name, "status": event.status, "timezone": event.timezone},
        "current": current,
        "queue": queue,
        "total_duration_ms": sum(q["duration_ms"] for q in queue),  # MOD-383: resolved display durations
        "next_reset_ts": next_reset,
        "playlist_url": f"https://open.spotify.com/playlist/{playlist_id}",
        "default_role": default_role_name,
        "current_track_id": playback_state["track_id"] if current else watchdog.get("current_track"),
        "volume_percent": watchdog.get("volume_percent"),
        "active_device_name": watchdog.get("active_device_name"),
        "foreign_context": bool(watchdog.get("foreign_context")),
        "sunrise_source": cfg.sunrise_source if cfg else "sunrise",  # block 12: reset mode key kept
        "reset_mode_label": _reset_mode_label(cfg),  # block 10: label of the configured reset mode
        "server_version": get_version(),
    }


@router.get("/stats")
def public_stats(db: Session = Depends(get_db)):
    return stats.public_stats(db, _active_event(db))


@router.get("/waveforms")
def public_waveforms(ids: str = "", db: Session = Depends(get_db)):
    """D-453: DB-only waveform buckets - map track_id -> 300 ints (0..255), only rows
    with status "ok". Never calls the Spotify API."""
    from ..models import TrackWaveform

    out: dict[str, list[int]] = {}
    track_ids = [t.strip() for t in (ids or "").split(",") if t.strip()][:200]
    for tid in track_ids:
        row = db.get(TrackWaveform, tid)
        if row is not None and row.status == "ok" and row.buckets:
            try:
                out[tid] = json.loads(row.buckets)
            except Exception:
                continue
    return {"waveforms": out}


@router.get("/stats/charts")
def public_stats_charts(db: Session = Depends(get_db)):
    """Aggregate chart data for the public page: songs per user (no budgets), adds per day
    and plays per song (block 7: counted from PlayHistory - one row per recognized
    playback start, not per title occurrence in the playlist). E2: plays_per_song
    counts only fully played songs (daemon-confirmed seconds cover >= threshold of the
    song duration); partial_plays_per_song counts plays with >= 1 confirmed second
    below the threshold. Both list EVERY song of the event, value 0 included."""
    from collections import Counter

    event = _active_event(db)
    if event is None:
        return {"per_user": [], "adds_per_day": [], "plays_per_song": [], "partial_plays_per_song": []}
    songs = db.execute(select(Song).where(Song.event_id == event.id)).scalars().all()
    users = {u.id: display_name_of(u) for u in db.execute(select(User)).scalars().all()}
    per_user = Counter()
    minutes = {}
    for s in songs:
        if s.added_by_user_id is None:
            continue
        name = users.get(s.added_by_user_id, "?")
        per_user[name] += 1
        minutes[name] = minutes.get(name, 0) + s.duration_ms // 60000
    from ..models import AuditLog, PlayHistory

    adds = Counter()
    for a in db.execute(select(AuditLog).where(AuditLog.action.in_(["song_add", "song_add_override"]))).scalars().all():
        payload = json.loads(a.payload_json)
        if payload.get("event_id") == event.id:
            adds[a.ts[:10]] += 1
    # block 7 + C2 + E2: plays per song from PlayHistory (one row per playback start /
    # track change); EVERY song of the active event is listed, plays=0 included,
    # sorted by plays descending then playlist position ascending (no cap).
    # E2: only daemon-confirmed full plays count in plays_per_song; plays with at
    # least one confirmed second below the threshold land in partial_plays_per_song
    from ..scheduler.jobs import play_confirmation
    from ..services.playlist import song_display_fields

    caches = {c.spotify_track_id: c for c in db.execute(select(TrackCache)).scalars().all()}
    duration_by_song = {s.id: s.duration_ms for s in songs}
    plays = Counter()
    partials = Counter()
    for ph in db.execute(select(PlayHistory).where(PlayHistory.event_id == event.id)).scalars().all():
        _, is_full, is_partial = play_confirmation(db, ph.id, duration_by_song.get(ph.song_id, 0))
        if is_full:
            plays[ph.song_id] += 1
        elif is_partial:
            partials[ph.song_id] += 1
    def _chart_rows(counter: Counter) -> list[dict]:
        # sorted by count descending then playlist position ascending (no cap)
        ordered = sorted(songs, key=lambda s: (-counter.get(s.id, 0), s.position_in_playlist, s.id))
        rows = []
        for song in ordered:
            title, _, _ = song_display_fields(song, caches.get(song.spotify_track_id))
            # B1: position included so the frontend can label the category axis "#{position} {title}"
            rows.append({"title": title, "plays": counter.get(song.id, 0), "position": song.position_in_playlist})
        return rows

    return {
        "per_user": [{"name": n, "songs": c, "minutes": minutes.get(n, 0)} for n, c in per_user.most_common()],
        "adds_per_day": [{"day": d, "count": c} for d, c in sorted(adds.items())],
        "plays_per_song": _chart_rows(plays),
        "partial_plays_per_song": _chart_rows(partials),
    }
