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

from .tokens import *  # sibling (split module)
from .tokens import _token_cipher_key  # sibling private name (split module)
from .tokens import _xor_crypt  # sibling private name (split module)
from .tokens import _xor_decrypt  # sibling private name (split module)
from .tokens import _runtime_tokens  # sibling private name (split module)

async def webapi_action(db: Session, action: str, spotify_client, actor_id: int | None, args: dict | None = None) -> dict:
    """Web API control channel with the playback account token (ANF-109)."""
    args = args or {}
    token = await get_valid_token(db, "playback", spotify_client)
    if not token:
        return {"ok": False, "error": {"code": "no_token", "message": "Kein Playback-Token vorhanden"}}
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    device_id = args.get("device_id")
    if action == "play":
        await spotify_client.start_playback(token, device_id=device_id)
    elif action == "pause":
        await spotify_client.pause_playback(token, device_id=device_id)
    elif action == "volume":
        await spotify_client.set_volume(token, int(args.get("percent", 50)), device_id=device_id)
    elif action == "start_playlist":
        if event is None:
            return {"ok": False, "error": {"code": "no_event", "message": "Kein aktives Event"}}
        await spotify_client.start_playback(token, context_uri=f"spotify:playlist:{event.active_playlist_id}", device_id=device_id)
    elif action == "next":
        await spotify_client.next_track(token, device_id=device_id)
    elif action == "shuffle":
        # D-103: args {"state": bool} -> PUT /v1/me/player/shuffle
        await spotify_client.set_shuffle(token, bool(args.get("state", False)), device_id=device_id)
    elif action == "repeat":
        # D-103: args {"state": "off"|"track"|"context"} -> PUT /v1/me/player/repeat
        mode = str(args.get("state", ""))
        if mode not in ("off", "track", "context"):
            return {"ok": False, "error": {"code": "bad_args", "message": "state muss off, track oder context sein"}}
        await spotify_client.set_repeat(token, mode, device_id=device_id)
    else:
        return {"ok": False, "error": {"code": "unknown_action", "message": f"Unbekannte Aktion: {action}"}}
    audit.log_action(db, "playback_command", {"channel": "web_api", "action": action, "args": args, "device_id": device_id}, actor_user_id=actor_id)  # MOD-140: device_id where present
    db.commit()
    return {"ok": True, "state": {"action": action, "device_id": device_id}}


_daemon_http_client: httpx.AsyncClient | None = None


_daemon_http_client_loop: "asyncio.AbstractEventLoop | None" = None


def _get_daemon_client() -> httpx.AsyncClient:
    """D-516: one persistent AsyncClient (keep-alive) for all daemon commands instead
    of a new client per command; recreated when closed. D-517: an AsyncClient is bound
    to the event loop it was created on - when called from a different (e.g. short-lived
    background) loop, a fresh client is created for that loop instead of reusing the
    foreign one, whose connection pool fails with "Event loop is closed"."""
    global _daemon_http_client, _daemon_http_client_loop
    loop = asyncio.get_running_loop()
    if (
        _daemon_http_client is None
        or getattr(_daemon_http_client, "is_closed", False)
        or _daemon_http_client_loop is not loop
    ):
        import sys as _sys
        _pkg = _sys.modules[__package__]
        # write through the package so package-attr readers (pb._daemon_http_client) stay in sync
        _pkg._daemon_http_client = httpx.AsyncClient(timeout=10.0)
        _pkg._daemon_http_client_loop = loop
        _daemon_http_client = _pkg._daemon_http_client
        _daemon_http_client_loop = loop
    return _daemon_http_client


async def daemon_action(db: Session, device_id: int, action: str, actor_id: int | None, args: dict | None = None, client: httpx.AsyncClient | None = None) -> dict:
    """Forward a command to the daemon listener with the device token (ANF-106).

    MOD-351: open_playlist gets the real URI of the active event's playlist here
    (spotify:playlist:{event.active_playlist_id}); the frontend never sends a URI.
    D-517: `client` is an optional caller-provided AsyncClient - background jobs that
    run in their own short-lived event loop pass a per-call client created and closed
    inside that same loop (an AsyncClient is bound to the loop it was created on;
    cross-loop use of the shared client fails with "Event loop is closed"). Without
    `client` the persistent shared client of the current (main) loop is used.
    """
    device = db.get(PlaybackDevice, device_id)
    if device is None:
        return {"ok": False, "error": {"code": "no_device", "message": "Gerät unbekannt"}}
    if not device.listener_address:
        return {"ok": False, "error": {"code": "daemon_unreachable", "message": "Daemon nicht erreichbar (kein Heartbeat)"}}
    # plain token is restored from the encrypted DB copy after a container restart (no rotation needed)
    plain = get_runtime_token(db, device_id)
    if not plain:
        return {"ok": False, "error": {"code": "no_token", "message": "Kein Device-Token vorhanden (Token rotieren)"}}
    args = dict(args or {})
    if action == "open_playlist":
        # MOD-351: resolve the active event's playlist server-side; defined error without an event
        event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
        if event is None:
            return {"ok": False, "error": {"code": "no_event", "message": "Kein aktives Event"}}
        args["playlist_uri"] = f"spotify:playlist:{event.active_playlist_id}"
        # MOD-370: first queue track with playlist context, so the daemon can start
        # playback via MPRIS OpenUri without any Web API call (DB-only)
        first = db.execute(
            select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist, Song.id)
        ).scalars().first()
        if first is not None:
            args["context_track_uri"] = f"spotify:track:{first.spotify_track_id}?context=spotify:playlist:{event.active_playlist_id}"
    host, _, port = device.listener_address.partition(":")
    url = f"http://{host}:{port}/command"
    http = client if client is not None else _get_daemon_client()
    response = await http.post(url, json={"command": action, "args": args or {}}, headers={"X-Device-Token": plain})
    audit.log_action(db, "playback_command", {"channel": "daemon", "device_id": device_id, "action": action, "args": args}, actor_user_id=actor_id)
    db.commit()
    try:
        return response.json()
    except Exception:
        return {"ok": False, "error": {"code": "bad_response", "message": f"HTTP {response.status_code}"}}

