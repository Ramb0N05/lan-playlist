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


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _token_cipher_key() -> bytes:
    from ...config import get_settings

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
    from ...config import get_settings
    from ...spotify.client import InvalidGrantError, SpotifyClient
    from ...timeutil import parse_iso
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
    from ...spotify.client import SpotifyError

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


_runtime_tokens: dict[int, str] = {}


def remember_device_token(device_id: int, plain: str) -> None:
    _runtime_tokens[device_id] = plain


def daemon_freshness_threshold_sec() -> float:
    """Daemon report counts as fresh within max(3 * heartbeat_expected_interval_sec, 5 s)."""
    from ...config import get_settings

    expected = get_settings().heartbeat_expected_interval_sec
    return max(3 * expected, 5.0)

