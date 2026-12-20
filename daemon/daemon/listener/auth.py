"""Listener auth (MOD-D3): device-token check against the sha256 of the configured token."""

from __future__ import annotations

import hashlib

from fastapi import HTTPException, Request


def make_authorizer(token_hash: str):
    def _authorized(request: Request, x_device_token: str | None) -> None:
        if not x_device_token or hashlib.sha256(x_device_token.encode()).hexdigest() != token_hash:
            raise HTTPException(401, {"ok": False, "error": {"code": "unauthorized", "message": "invalid device token (ANF-106)"}})

    return _authorized
