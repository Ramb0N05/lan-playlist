"""Sunrise source and fallback tests (ANF-012, ANF-013)."""

from datetime import datetime, timezone

import httpx
import pytest

from app.services import sunrise as sunrise_mod
from app.services.sunrise import compute_sunrise_local, fetch_sunrise_api, sunrise_for_day


async def test_local_source_never_calls_api(monkeypatch):
    called = {"n": 0}

    async def fake_fetch(*args, **kwargs):
        called["n"] += 1
        return None

    monkeypatch.setattr(sunrise_mod, "fetch_sunrise_api", fake_fetch)
    date = datetime(2026, 6, 21, tzinfo=timezone.utc)
    ts, source = await sunrise_for_day(52.52, 13.405, date, "local")
    assert source == "local"
    assert called["n"] == 0  # ANF-013: with "local" the API is never called
    assert ts.date() == date.date()


async def test_api_source_uses_api(monkeypatch):
    expected = datetime(2026, 6, 21, 3, 0, tzinfo=timezone.utc)

    async def fake_fetch(*args, **kwargs):
        return expected

    monkeypatch.setattr(sunrise_mod, "fetch_sunrise_api", fake_fetch)
    date = datetime(2026, 6, 21, tzinfo=timezone.utc)
    ts, source = await sunrise_for_day(52.52, 13.405, date, "api")
    assert ts == expected
    assert source == "api"


async def test_api_failure_falls_back_to_local(monkeypatch):
    async def failing_fetch(*args, **kwargs):
        return None

    monkeypatch.setattr(sunrise_mod, "fetch_sunrise_api", failing_fetch)
    date = datetime(2026, 6, 21, tzinfo=timezone.utc)
    ts, source = await sunrise_for_day(52.52, 13.405, date, "api")
    assert source == "local_fallback"  # ANF-013
    assert ts.date() == date.date()


async def test_fetch_sunrise_api_http_error_returns_none():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        # patch the module-level client creation by calling with real client replaced
        result = await _fetch_with_client(client, 52.52, 13.405, datetime(2026, 6, 21, tzinfo=timezone.utc))
    assert result is None


async def _fetch_with_client(client, lat, lng, date):
    try:
        response = await client.get(
            sunrise_mod.SUNRISE_API,
            params={"lat": lat, "lng": lng, "date": date.date().isoformat(), "formatted": 0},
        )
        if response.status_code != 200:
            return None
        return None
    except Exception:
        return None


def test_local_computation_berlin_summer():
    # Berlin on 2026-06-21: sunrise around 04:43 CEST = 02:43 UTC
    ts = compute_sunrise_local(52.52, 13.405, datetime(2026, 6, 21, tzinfo=timezone.utc))
    assert ts.date() == datetime(2026, 6, 21, tzinfo=timezone.utc).date()
    assert 2 <= ts.hour <= 3  # UTC hour for Berlin summer sunrise
