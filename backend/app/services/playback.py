"""Playback control: Web API channel and Daemon channel (ANF-076..079, ANF-106, ANF-109)."""

from __future__ import annotations

import hashlib
import json
import os

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AppSetting, Event, PlaybackDevice, SpotifyAccount, TrackCache
from ..timeutil import parse_iso, utcnow_iso
from . import audit


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _token_cipher_key() -> bytes:
    from ..config import get_settings

    secret = get_settings().session_secret.encode()
    return hashlib.sha256(b"lan-playlist-device-token-v1:" + secret).digest()


def _xor_crypt(plain: str, key: bytes) -> str:
    """Keyed stream cipher (SHA256 keystream) so the plain token never rests in the DB unprotected."""
    nonce = os.urandom(16)
    data = plain.encode()
    out = bytearray()
    counter = 0
    for i in range(0, len(data), 32):
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(b ^ c for b, c in zip(data[i : i + 32], block))
        counter += 1
    return nonce.hex() + ":" + out.hex()


def _xor_decrypt(blob: str, key: bytes) -> str:
    nonce_hex, data_hex = blob.split(":", 1)
    nonce = bytes.fromhex(nonce_hex)
    data = bytes.fromhex(data_hex)
    out = bytearray()
    counter = 0
    for i in range(0, len(data), 32):
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(b ^ c for b, c in zip(data[i : i + 32], block))
        counter += 1
    return bytes(out).decode()


def store_device_token(db: Session, device_id: int, plain: str) -> None:
    """Persist the device token (encrypted with a SESSION_SECRET-derived key) so it
    survives container restarts without rotation; the hash stays the auth credential."""
    row = db.get(AppSetting, f"device_token_enc_{device_id}")
    if row is None:
        row = AppSetting(key=f"device_token_enc_{device_id}", value="")
        db.add(row)
    row.value = _xor_crypt(plain, _token_cipher_key())
    remember_device_token(device_id, plain)


def get_runtime_token(db: Session, device_id: int) -> str | None:
    """Plain token for daemon forwarding; restored from the encrypted DB copy after a restart."""
    plain = _runtime_tokens.get(device_id)
    if plain:
        return plain
    row = db.get(AppSetting, f"device_token_enc_{device_id}")
    if row and row.value:
        try:
            plain = _xor_decrypt(row.value, _token_cipher_key())
        except Exception:
            return None
        remember_device_token(device_id, plain)
        return plain
    return None


def get_account_token(db: Session, account: str) -> str | None:
    acc = db.execute(select(SpotifyAccount).where(SpotifyAccount.account == account)).scalar_one_or_none()
    return acc.access_token if acc else None


async def get_valid_token(db: Session, account: str, spotify_client=None) -> str | None:
    """Return a usable access token, refreshing it first if expired (ANF-151).

    On invalid_grant the account is marked as needing re-authorization
    instead of looping or crashing (ANF-151, NFR-013).
    """
    from ..config import get_settings
    from ..spotify.client import InvalidGrantError, SpotifyClient
    from ..timeutil import parse_iso
    from datetime import datetime, timezone

    acc = db.execute(select(SpotifyAccount).where(SpotifyAccount.account == account)).scalar_one_or_none()
    if acc is None or not acc.access_token:
        return None
    if acc.expires_at:
        try:
            if parse_iso(acc.expires_at) > datetime.now(timezone.utc):
                return acc.access_token
        except Exception:
            pass
    if not acc.refresh_token:
        return acc.access_token
    client = spotify_client or SpotifyClient()
    settings = get_settings()
    from ..spotify.client import SpotifyError

    try:
        tokens = await client.refresh_token(acc.refresh_token, settings.spotify_client_id, settings.spotify_client_secret)
    except InvalidGrantError:
        acc.access_token = None  # force re-auth (ANF-081/151)
        db.commit()
        return None
    except SpotifyError:
        return acc.access_token  # keep old token; next call may succeed
    from datetime import timedelta

    acc.access_token = tokens["access_token"]
    if tokens.get("refresh_token"):
        acc.refresh_token = tokens["refresh_token"]
    acc.expires_at = (datetime.now(timezone.utc) + timedelta(seconds=tokens.get("expires_in", 3600))).isoformat()
    db.commit()
    return acc.access_token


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
    else:
        return {"ok": False, "error": {"code": "unknown_action", "message": f"Unbekannte Aktion: {action}"}}
    audit.log_action(db, "playback_command", {"channel": "web_api", "action": action, "args": args}, actor_user_id=actor_id)
    db.commit()
    return {"ok": True, "state": {"action": action, "device_id": device_id}}


async def daemon_action(db: Session, device_id: int, action: str, actor_id: int | None, args: dict | None = None) -> dict:
    """Forward a command to the daemon listener with the device token (ANF-106)."""
    device = db.get(PlaybackDevice, device_id)
    if device is None:
        return {"ok": False, "error": {"code": "no_device", "message": "Gerät unbekannt"}}
    if not device.listener_address:
        return {"ok": False, "error": {"code": "daemon_unreachable", "message": "Daemon nicht erreichbar (kein Heartbeat)"}}
    # plain token is restored from the encrypted DB copy after a container restart (no rotation needed)
    plain = get_runtime_token(db, device_id)
    if not plain:
        return {"ok": False, "error": {"code": "no_token", "message": "Kein Device-Token vorhanden (Token rotieren)"}}
    host, _, port = device.listener_address.partition(":")
    url = f"http://{host}:{port}/command"
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(url, json={"command": action, "args": args or {}}, headers={"X-Device-Token": plain})
    audit.log_action(db, "playback_command", {"channel": "daemon", "device_id": device_id, "action": action, "args": args}, actor_user_id=actor_id)
    db.commit()
    try:
        return response.json()
    except Exception:
        return {"ok": False, "error": {"code": "bad_response", "message": f"HTTP {response.status_code}"}}


_runtime_tokens: dict[int, str] = {}


def remember_device_token(device_id: int, plain: str) -> None:
    _runtime_tokens[device_id] = plain


async def resolve_current_track(db: Session, track_id: str | None) -> dict | None:
    """Resolve a track id to display metadata, identical for monitoring and public status.

    Fallback chain: Song row -> TrackCache -> Spotify API get_track (cache upsert) (ANF-032).
    """
    if not track_id:
        return None
    from ..models import Song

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
                from ..spotify.client import SpotifyClient

                data = await SpotifyClient().get_track(track_id, token)
                images = (data.get("album") or {}).get("images") or []
                cache = TrackCache(
                    spotify_track_id=track_id,
                    title=data["name"],
                    artist=", ".join(a["name"] for a in data.get("artists", [])),
                    duration_ms=data.get("duration_ms", 0),
                    cover_url=images[-1]["url"] if images else None,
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
    resolved = await resolve_current_track(db, watchdog.get("current_track"))
    return {
        "watchdog": watchdog,
        "current_track": {
            "title": resolved["title"] if resolved else None,
            "artist": resolved["artist"] if resolved else None,
            "id": watchdog.get("current_track"),
        },
        "devices": device_info,
        "spotify_accounts": accounts,
        "server_time": utcnow_iso(),
    }
