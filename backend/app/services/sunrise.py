"""Sunrise calculation (ANF-012, ANF-013).

Source "api" queries api.sunrise-sunset.org; on any failure (timeout, 429,
error) it falls back to the local astral computation and the fallback is
recorded with source "local_fallback". Source "local" never calls the API.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import httpx
from astral import LocationInfo
from astral.sun import sun

logger = logging.getLogger(__name__)

SUNRISE_API = "https://api.sunrise-sunset.org/json"


async def fetch_sunrise_api(lat: float, lng: float, date: datetime) -> datetime | None:
    """Query sunrise-sunset.org; returns UTC sunrise or None on any failure."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                SUNRISE_API,
                params={"lat": lat, "lng": lng, "date": date.date().isoformat(), "formatted": 0},
            )
        if response.status_code != 200:
            logger.warning("sunrise API returned %s", response.status_code)
            return None
        data = response.json()
        if data.get("status") != "OK":
            return None
        return datetime.fromisoformat(data["results"]["sunrise"]).astimezone(timezone.utc)
    except Exception as exc:  # timeout, network, parse errors -> fallback
        logger.warning("sunrise API failed (%s), using local fallback", exc)
        return None


def compute_sunrise_local(lat: float, lng: float, date: datetime) -> datetime:
    """Local astral computation from coordinates (ANF-013)."""
    location = LocationInfo("event", "event", "Europe/Berlin", lat, lng)
    sunrise = sun(location.observer, date=date.date(), tzinfo=timezone.utc)["sunrise"]
    return sunrise.astimezone(timezone.utc)


async def sunrise_for_day(lat: float, lng: float, date: datetime, source: str) -> tuple[datetime, str]:
    """Return (sunrise_utc, source_used) for the given source ('api'|'local')."""
    if source == "local":
        return compute_sunrise_local(lat, lng, date), "local"
    api_result = await fetch_sunrise_api(lat, lng, date)
    if api_result is not None:
        return api_result, "api"
    return compute_sunrise_local(lat, lng, date), "local_fallback"
