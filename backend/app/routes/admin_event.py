"""Event management routes (ANF-001..007, ANF-070, ANF-071, ANF-150..152)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import require_admin, require_permission
from ..db import get_db
from ..models import Event, EventConfig, SpotifyAccount, User
from ..schemas import AuthorizeRequest, EventConfigUpdateRequest, EventCreateRequest, EventUpdateRequest, VolumeScheduleUpdateRequest
from ..services import audit
from ..spotify.auth import auth_states, build_authorize_url, parse_redirected_url
from ..spotify.links import LinkParseError, parse_playlist_id
from ..spotify.client import SpotifyClient
from ..timeutil import parse_iso, utcnow_iso


router = APIRouter(prefix="/api/admin", tags=["admin-events"])


def _validate_event_times(start_ts: str, end_ts: str) -> None:
    start, end = parse_iso(start_ts), parse_iso(end_ts)
    if start >= end:
        raise HTTPException(422, {"error": {"code": "invalid_window", "message": "start_ts muss vor end_ts liegen (ANF-070)"}})


# D-444: fields whose change invalidates the computed reset times
_RESET_RELEVANT_FIELDS = ("sunrise_source", "reset_fixed_time", "location_lat", "location_lng", "timezone", "start_ts")


async def _recompute_reset_times(db: Session, event_id: int) -> None:
    """D-444: drop the recalc marker and recompute the reset times in the same request,
    so the next status poll already serves the new time. Already applied days
    (sunrise_applied) are never rewritten; TIME-FROZEN days keep their old row."""
    from ..models import AppSetting
    from ..scheduler import jobs

    marker = db.get(AppSetting, f"reset_times_computed_at_{event_id}")
    if marker is not None:
        db.delete(marker)
        db.flush()  # autoflush is off: the throttle check must not see the stale marker
    event = db.get(Event, event_id)
    if event is None:
        return
    try:
        await jobs.ensure_sunrise_times(db, event)
        db.commit()
    except Exception:
        import logging

        logging.getLogger("lan-playlist").warning("reset-time recompute failed for event %s", event_id, exc_info=True)
        db.rollback()


async def _playlist_display_name(db: Session, playlist_id: str) -> str | None:
    """MOD-356: playlist name via GET /v1/playlists/{id} (ANF-155 whitelisted),
    fetched once and cached in AppSetting so the list view itself causes no
    repeated Spotify calls. None when not resolvable (UI falls back to the id)."""
    from ..models import AppSetting

    row = db.get(AppSetting, f"playlist_name_{playlist_id}")
    if row and row.value:
        return row.value
    from ..services.playback import get_valid_token

    token = await get_valid_token(db, "admin", SpotifyClient())
    if not token:
        return None
    try:
        data = await SpotifyClient().get_playlist(playlist_id, token)
    except Exception as exc:
        import logging

        logging.getLogger("lan-playlist").warning("playlist name lookup failed for %s: %s", playlist_id, exc)
        return None
    name = data.get("name") if isinstance(data, dict) else None
    if name:
        if row is None:
            row = AppSetting(key=f"playlist_name_{playlist_id}", value="")
            db.add(row)
        row.value = name
        db.commit()
    return name


@router.get("/events")
async def list_events(db: Session = Depends(get_db), admin: User = Depends(require_permission("events.view"))):
    events = db.execute(select(Event).order_by(Event.id.desc())).scalars().all()
    out = []
    for e in events:
        cfg = db.get(EventConfig, e.id)
        out.append({
            "id": e.id, "name": e.name, "start_ts": e.start_ts, "end_ts": e.end_ts, "status": e.status,
            "active_playlist_id": e.active_playlist_id, "active_playlist_name": await _playlist_display_name(db, e.active_playlist_id),  # MOD-356
            "timezone": e.timezone, "latest_add_time": e.latest_add_time,
            "location_lat": e.location_lat, "location_lng": e.location_lng,
            "config": {
                "budget_day1_min": cfg.budget_day1_min, "budget_following_days_min": cfg.budget_following_days_min,
                "max_song_min": cfg.max_song_min, "bonus_min_min": cfg.bonus_min_min, "bonus_max_min": cfg.bonus_max_min,
                "bonus_per_day": cfg.bonus_per_day, "add_after_sunrise": bool(cfg.add_after_sunrise),
                "gaming_required": bool(cfg.gaming_required), "budget_reset_mode": cfg.budget_reset_mode,
                "sunrise_source": cfg.sunrise_source,
                "reset_fixed_time": cfg.reset_fixed_time,  # block 12
                "add_mode": cfg.add_mode,  # D-558: song-add position mode
                "volume_mode": cfg.volume_mode,  # volume slider mode on the public page
            } if cfg else None,
        })
    from ..services import reset_time

    # block 12: the frontend disables the Mars option while the JPL ephemeris is missing
    return {"events": out, "ephemeris_available": reset_time.ephemeris_available()}


@router.post("/events", status_code=201)
async def create_event(payload: EventCreateRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("events.manage"))):
    _validate_event_times(payload.start_ts, payload.end_ts)
    if not payload.timezone or payload.location_lat is None or payload.location_lng is None:
        raise HTTPException(422, {"error": {"code": "missing_fields", "message": "Zeitzone und Koordinaten sind Pflicht (ANF-001)"}})
    if payload.bonus_min_min > payload.bonus_max_min:
        raise HTTPException(422, {"error": {"code": "bad_bonus_range", "message": "Bonus-Bereich ungültig (ANF-070)"}})
    try:
        playlist_id = parse_playlist_id(payload.active_playlist_id)
    except LinkParseError:
        raise HTTPException(422, {"error": {"code": "bad_playlist", "message": "Playlist-ID oder -Link ungültig (ANF-006)"}})
    # ANF-003: exactly one active event; creating a new one archives the previous
    previous = db.execute(select(Event).where(Event.status == "active")).scalars().all()
    for old in previous:
        old.status = "archived"
        audit.log_action(db, "event_status_change", {"event_id": old.id, "to": "archived"}, actor_user_id=admin.id)
        # D-472: waveform recordings are event-scoped - clean up the archived event's rows
        from ..services import waveform_recording

        waveform_recording.delete_event_recordings(db, old.id)
    event = Event(
        name=payload.name,
        start_ts=parse_iso(payload.start_ts).isoformat(),
        end_ts=parse_iso(payload.end_ts).isoformat(),
        latest_add_time=parse_iso(payload.latest_add_time).isoformat() if payload.latest_add_time else None,
        active_playlist_id=playlist_id,
        status="active",
        location_lat=payload.location_lat,
        location_lng=payload.location_lng,
        timezone=payload.timezone,
        created_at=utcnow_iso(),
    )
    db.add(event)
    db.flush()
    config = EventConfig(
        event_id=event.id,
        budget_day1_min=payload.budget_day1_min,
        budget_following_days_min=payload.budget_following_days_min,
        max_song_min=payload.max_song_min,
        bonus_min_min=payload.bonus_min_min,
        bonus_max_min=payload.bonus_max_min,
        bonus_per_day=payload.bonus_per_day,
        add_after_sunrise=1 if payload.add_after_sunrise else 0,
        gaming_required=1 if payload.gaming_required else 0,
        budget_reset_mode=payload.budget_reset_mode,
        sunrise_source=payload.sunrise_source,
        reset_fixed_time=payload.reset_fixed_time,
    )
    db.add(config)
    audit.log_action(db, "config_change", {"event_id": event.id, "created": True}, actor_user_id=admin.id)
    db.commit()
    # import existing playlist contents (external playlist may be non-empty)
    try:
        from ..services.playback import get_valid_token
        from ..services.playlist import sync_playlist_from_spotify
        from ..spotify.client import SpotifyClient

        token = await get_valid_token(db, "admin", SpotifyClient())
        if token:
            await sync_playlist_from_spotify(db, SpotifyClient(), event, token)
    except Exception as exc:
        import logging

        logging.getLogger("lan-playlist").warning("initial playlist sync failed: %s", exc)
    return {"id": event.id, "status": event.status}


@router.put("/events/{event_id}")
async def update_event(event_id: int, payload: EventUpdateRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("events.manage"))):
    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Event nicht gefunden"}})
    fields = ("name", "start_ts", "end_ts", "latest_add_time", "active_playlist_id", "timezone")
    old_values = {f: getattr(event, f) for f in fields}  # MOD-140: for the audit payload
    for field in fields:
        value = getattr(payload, field)
        if value is not None:
            if field == "active_playlist_id":
                try:
                    value = parse_playlist_id(value)
                except LinkParseError:
                    raise HTTPException(422, {"error": {"code": "bad_playlist", "message": "Playlist-ID oder -Link ungültig (ANF-006)"}})
            setattr(event, field, parse_iso(value).isoformat() if field in ("start_ts", "end_ts", "latest_add_time") and value else value)
    if payload.location_lat is not None:
        event.location_lat = payload.location_lat
    if payload.location_lng is not None:
        event.location_lng = payload.location_lng
    if parse_iso(event.start_ts) >= parse_iso(event.end_ts):
        raise HTTPException(422, {"error": {"code": "invalid_window", "message": "start_ts muss vor end_ts liegen"}})
    changes = {k: v for k, v in payload.model_dump(exclude_none=True).items()}
    # MOD-140: config_change carries key/old_value/new_value (single change) for the audit view
    change_payload: dict = {"event_id": event_id, "changes": changes}
    if len(changes) == 1:
        key = next(iter(changes))
        change_payload.update({"key": key, "old_value": old_values.get(key), "new_value": changes[key]})
    else:
        change_payload["keys"] = sorted(changes)
    # block 12: the event form also carries the reset mode + fixed time -> persist on the config
    config = db.get(EventConfig, event_id)
    if config is not None:
        if payload.sunrise_source is not None:
            config.sunrise_source = payload.sunrise_source
        if payload.reset_fixed_time is not None:
            config.reset_fixed_time = payload.reset_fixed_time
    audit.log_action(db, "config_change", change_payload, actor_user_id=admin.id)
    db.commit()
    # D-444: a change of any reset-relevant field recomputes the reset times at once
    if any(f in changes for f in _RESET_RELEVANT_FIELDS):
        await _recompute_reset_times(db, event_id)
    return {"ok": True}


@router.put("/events/{event_id}/config")
async def update_config(event_id: int, payload: EventConfigUpdateRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("events.manage"))):
    config = db.get(EventConfig, event_id)
    if config is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Config nicht gefunden"}})
    changed_fields = payload.model_dump(exclude_none=True)
    old_config = {k: getattr(config, k) for k in changed_fields}  # MOD-140: capture before mutation
    for field, value in changed_fields.items():
        if field in ("add_after_sunrise", "gaming_required"):
            setattr(config, field, 1 if value else 0)
        else:
            setattr(config, field, value)
    changes = changed_fields
    # MOD-140: config_change carries key/old_value/new_value (single change) for the audit view
    change_payload = {"event_id": event_id, "config_changes": changes}
    if len(changes) == 1:
        key = next(iter(changes))
        change_payload.update({"key": key, "old_value": old_config.get(key), "new_value": changes[key]})
    else:
        change_payload["keys"] = sorted(changes)
    audit.log_action(db, "config_change", change_payload, actor_user_id=admin.id)
    db.commit()
    # D-444: a change of any reset-relevant field recomputes the reset times at once
    if any(f in changes for f in _RESET_RELEVANT_FIELDS):
        await _recompute_reset_times(db, event_id)
    return {"ok": True}


@router.get("/events/{event_id}/reset-preview")
async def reset_preview(
    event_id: int,
    source: str = "sunrise",
    fixed_time: str | None = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("events.manage")),
):
    """D-514: preview of the next reset term for today's event day - computed via
    compute_reset_utc WITHOUT persistence (db=None, so the kad_mars double-use lock is
    not written; no SunriseTime row, no AppSetting write). Ephemeris missing,
    open-meteo down or TIME FROZEN -> {"ts": null, "source": ..., "error": code},
    never a 500."""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from ..services import reset_time

    if source not in reset_time.RESET_MODES:
        raise HTTPException(422, {"error": {"code": "invalid_source", "message": f"Unbekannter Reset-Modus: {source}"}})
    if fixed_time is not None and reset_time.parse_fixed_time(fixed_time) is None:
        raise HTTPException(422, {"error": {"code": "invalid_fixed_time", "message": "fixed_time muss hh:mm sein"}})
    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Veranstaltung nicht gefunden"}})
    local_day = datetime.now(ZoneInfo(event.timezone)).date()  # today's event day
    cfg = SimpleNamespace(sunrise_source=source, reset_fixed_time=fixed_time)
    try:
        result = await reset_time.compute_reset_utc(event, cfg, local_day, db=None)
    except Exception:
        result = None
    if result is not None:
        ts, src = result
        return {"ts": ts.isoformat(), "source": src, "error": None}
    # TIME FROZEN - derive a specific error code without any write
    if source in ("kad_sun", "kad_mars"):
        try:
            reset_time.fetch_hourly_temps(event.location_lat, event.location_lng, event.timezone)
            code = "time_frozen" if reset_time.ephemeris_available() else "ephemeris_missing"
        except Exception:
            code = "weather_unavailable"
    elif source in ("sunrise", "mars"):
        code = "ephemeris_missing" if not reset_time.ephemeris_available() else "time_frozen"
    else:
        code = "time_frozen"
    return {"ts": None, "source": source, "error": code}


@router.get("/events/{event_id}/volume-schedule")
def get_volume_schedule(event_id: int, db: Session = Depends(get_db), admin: User = Depends(require_permission("events.manage"))):
    """Volume schedule points of the event, sorted by minute of day."""
    from ..models import EventVolumeSchedule

    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Veranstaltung nicht gefunden"}})
    rows = db.execute(
        select(EventVolumeSchedule).where(EventVolumeSchedule.event_id == event_id).order_by(EventVolumeSchedule.minute_of_day)
    ).scalars().all()
    return {"points": [{"minute": r.minute_of_day, "percent": r.percent} for r in rows]}


@router.put("/events/{event_id}/volume-schedule")
def update_volume_schedule(event_id: int, payload: VolumeScheduleUpdateRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("events.manage"))):
    """Atomically replace all schedule points of the event (delete + insert in one
    write transaction). Audit: config_change with key volume_schedule."""
    from sqlalchemy import delete as sa_delete

    from ..db import write_txn
    from ..models import EventVolumeSchedule

    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Veranstaltung nicht gefunden"}})
    points = [{"minute": p.minute, "percent": p.percent} for p in payload.points]

    def _replace(db_: Session) -> None:
        db_.execute(sa_delete(EventVolumeSchedule).where(EventVolumeSchedule.event_id == event_id))
        for p in payload.points:
            db_.add(EventVolumeSchedule(event_id=event_id, minute_of_day=p.minute, percent=p.percent))

    write_txn(db, _replace)
    audit.log_action(db, "config_change", {"key": "volume_schedule", "event_id": event_id, "points": points}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True, "points": points}


@router.post("/events/{event_id}/finish")
def finish_event(event_id: int, db: Session = Depends(get_db), admin: User = Depends(require_permission("events.manage"))):
    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Event nicht gefunden"}})
    event.status = "finished"
    audit.log_action(db, "event_status_change", {"event_id": event_id, "to": "finished"}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True, "status": event.status}


@router.delete("/events/{event_id}")
def delete_event(event_id: int, db: Session = Depends(get_db), admin: User = Depends(require_permission("events.manage"))):
    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Event nicht gefunden"}})
    if event.status == "active":
        raise HTTPException(409, {"error": {"code": "active_event", "message": "Aktive Veranstaltung kann nicht gelöscht werden – zuerst abschließen"}})
    # delete dependent rows first (FK constraints), then the event
    from sqlalchemy import delete as sa_delete

    from ..models import EventConfig, PlayHistory, Song, SunriseTime, UserEventState

    for song_id in [s.id for s in db.execute(select(Song).where(Song.event_id == event_id)).scalars().all()]:
        db.execute(sa_delete(PlayHistory).where(PlayHistory.song_id == song_id))
    db.execute(sa_delete(Song).where(Song.event_id == event_id))
    db.execute(sa_delete(UserEventState).where(UserEventState.event_id == event_id))
    db.execute(sa_delete(SunriseTime).where(SunriseTime.event_id == event_id))
    db.execute(sa_delete(EventConfig).where(EventConfig.event_id == event_id))
    audit.log_action(db, "event_status_change", {"event_id": event_id, "deleted": True}, actor_user_id=admin.id)
    db.delete(event)
    db.commit()
    return {"ok": True}


@router.delete("/spotify/accounts/{account}")
def delete_spotify_account(account: str, db: Session = Depends(get_db), admin: User = Depends(require_permission("spotify.auth"))):
    """Remove the stored authorization of a Spotify account (tokens cleared)."""
    acc = db.execute(select(SpotifyAccount).where(SpotifyAccount.account == account)).scalar_one_or_none()
    if acc is None:
        raise HTTPException(404, {"error": {"code": "not_found", "message": "Konto nicht gefunden"}})
    acc.access_token = None
    acc.refresh_token = None
    acc.expires_at = None
    acc.spotify_user_id = None
    acc.spotify_display_name = None
    acc.spotify_email = None
    audit.log_action(db, "config_change", {"spotify_auth_deleted": account}, actor_user_id=admin.id)
    db.commit()
    return {"ok": True}


@router.get("/spotify/status")
def spotify_status(db: Session = Depends(get_db), admin: User = Depends(require_permission("spotify.auth"))):
    from ..spotify.auth import SCOPES
    from ..timeutil import utcnow_iso

    # Both accounts are always reported, even before the first authorization,
    # so the AdminUI can always show the Re-Auth buttons (ANF-081).
    result = {}
    for account in ("admin", "playback"):
        acc = db.execute(select(SpotifyAccount).where(SpotifyAccount.account == account)).scalar_one_or_none()
        result[account] = {
            "authorized_at": acc.authorized_at if acc else None,
            "expires_at": acc.expires_at if acc else None,
            "has_tokens": bool(acc and acc.access_token and acc.refresh_token),
            "scopes": acc.scopes if acc else SCOPES[account],
            "spotify_user_id": getattr(acc, "spotify_user_id", None) if acc else None,
            "spotify_display_name": getattr(acc, "spotify_display_name", None) if acc else None,
            "spotify_email": getattr(acc, "spotify_email", None) if acc else None,
            "refresh_expires_hint": "6 Monate nach Autorisierung (ANF-151)",
        }
    return {"accounts": result, "server_time": utcnow_iso()}


@router.get("/spotify/authorize")
def spotify_authorize(account: str, redirect_uri: str | None = None, db: Session = Depends(get_db), admin: User = Depends(require_permission("spotify.auth"))):
    from ..config import get_settings

    settings = get_settings()
    # redirect_uri must be registered in the Spotify app; LAN-local URIs are allowed.
    # default: the loopback URI (manual copy-back flow); LAN URI -> direct /callback handling.
    allowed = [u.strip() for u in (settings.spotify_redirect_uris or settings.spotify_redirect_uri).split(",") if u.strip()]
    redirect = redirect_uri if redirect_uri in allowed else allowed[0]
    state = auth_states.new_state(account, redirect)
    url = build_authorize_url(settings.spotify_client_id, redirect, account, state)
    return {"account": account, "state": state, "authorize_url": url, "redirect_uri": redirect}


@router.get("/callback", include_in_schema=False)
async def spotify_callback(code: str | None = None, state: str | None = None, error: str | None = None, request=None, db: Session = Depends(get_db)):
    """Direct callback handling (ANF-152): when the redirect URI points at this
    server (e.g. a LAN IP registered in the Spotify app), the browser lands here
    and the code is exchanged automatically; the manual URL copy-back in the
    AdminUI remains as fallback."""
    from fastapi.responses import HTMLResponse

    from ..config import get_settings

    if error:
        return HTMLResponse(f"<h1>Autorisierung fehlgeschlagen</h1><p>{error}</p>", status_code=400)
    if not code or not state:
        return HTMLResponse("<h1>Ungültiger Callback</h1>", status_code=400)
    entry = auth_states.pop(state)
    if entry is None:
        return HTMLResponse("<h1>Ungültiger state</h1>", status_code=400)
    account, redirect_uri = entry
    settings = get_settings()
    client = SpotifyClient()
    try:
        tokens = await client.exchange_code(code, redirect_uri, settings.spotify_client_id, settings.spotify_client_secret)
    except Exception as exc:
        return HTMLResponse(f"<h1>Token-Austausch fehlgeschlagen</h1><p>{exc}</p>", status_code=502)
    from datetime import datetime, timedelta, timezone

    from ..spotify.auth import SCOPES
    from ..timeutil import utcnow_iso

    acc = db.execute(select(SpotifyAccount).where(SpotifyAccount.account == account)).scalar_one_or_none()
    if acc is None:
        acc = SpotifyAccount(account=account, authorized_at=utcnow_iso(), scopes=SCOPES[account])
        db.add(acc)
    acc.access_token = tokens["access_token"]
    acc.refresh_token = tokens.get("refresh_token", acc.refresh_token)
    acc.expires_at = (datetime.now(timezone.utc) + timedelta(seconds=tokens.get("expires_in", 3600))).isoformat()
    acc.authorized_at = utcnow_iso()
    try:
        profile = await client.get_current_user_profile(acc.access_token)
        acc.spotify_user_id = profile.get("id")
        acc.spotify_display_name = profile.get("display_name")
        acc.spotify_email = profile.get("email")
    except Exception:
        pass  # identity is best-effort
    db.commit()
    return HTMLResponse("<h1>Autorisierung erfolgreich</h1><p>Dieses Fenster kann geschlossen werden.</p>")


@router.post("/spotify/authorize")
async def spotify_authorize_callback(payload: AuthorizeRequest, db: Session = Depends(get_db), admin: User = Depends(require_permission("spotify.auth"))):
    from ..config import get_settings
    from ..spotify.client import InvalidGrantError

    settings = get_settings()
    code, state = parse_redirected_url(payload.redirected_url)
    expected = auth_states.pop(state)
    if expected is None or expected[0] != payload.account:
        raise HTTPException(400, {"error": {"code": "bad_state", "message": "Ungültiger state (ANF-152)"}})
    redirect_uri = expected[1] or settings.spotify_redirect_uri
    client = SpotifyClient()
    try:
        tokens = await client.exchange_code(code, redirect_uri, settings.spotify_client_id, settings.spotify_client_secret)
    except InvalidGrantError:
        raise HTTPException(400, {"error": {"code": "invalid_grant", "message": "Code ungültig oder abgelaufen"}})
    acc = db.execute(select(SpotifyAccount).where(SpotifyAccount.account == payload.account)).scalar_one_or_none()
    from ..spotify.auth import SCOPES
    from ..timeutil import utcnow, utcnow_iso

    if acc is None:
        acc = SpotifyAccount(account=payload.account, authorized_at=utcnow_iso(), scopes=SCOPES[payload.account])
        db.add(acc)
    from datetime import datetime, timedelta, timezone

    acc.access_token = tokens["access_token"]
    acc.refresh_token = tokens.get("refresh_token", acc.refresh_token)
    acc.expires_at = (datetime.now(timezone.utc) + timedelta(seconds=tokens.get("expires_in", 3600))).isoformat()
    acc.authorized_at = utcnow_iso()
    try:
        profile = await client.get_current_user_profile(acc.access_token)
        acc.spotify_user_id = profile.get("id")
        acc.spotify_display_name = profile.get("display_name")
        acc.spotify_email = profile.get("email")
    except Exception:
        pass
    db.commit()
    return {"ok": True, "account": payload.account}
