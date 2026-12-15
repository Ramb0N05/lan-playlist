"""D-470 tests: configurable waveform source off|api|daemon.

Settings validation (invalid value aborts startup), the D-453 audio-analysis trigger
gate on mode "api", and the additive waveform_source field in /api/public/status.
No real Spotify call anywhere (S-03).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.config import Settings


# --- settings validation ---


def test_waveform_source_default_is_daemon(monkeypatch):
    # D-490: daemon loopback recording is the default source
    monkeypatch.delenv("WAVEFORM_SOURCE", raising=False)
    assert Settings().waveform_source == "daemon"


def test_waveform_source_accepts_all_three_values(monkeypatch):
    for value in ("off", "api", "daemon"):
        monkeypatch.setenv("WAVEFORM_SOURCE", value)
        assert Settings().waveform_source == value
    monkeypatch.delenv("WAVEFORM_SOURCE", raising=False)


def test_waveform_source_invalid_value_aborts_startup():
    # an invalid value raises a ValidationError when Settings is built -> the app
    # does not start with a wrong WAVEFORM_SOURCE
    with pytest.raises(ValidationError):
        Settings(waveform_source="spotify")
    with pytest.raises(ValidationError):
        Settings(waveform_source="")


# --- D-453 trigger gate: audio-analysis fetch only in mode "api" ---


def test_maybe_schedule_waveform_fetch_gated_off_in_daemon_mode(monkeypatch):
    from app.scheduler import jobs

    monkeypatch.setattr(jobs, "_waveform_trigger_enabled", True)
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(waveform_source="daemon"))
    assert jobs.maybe_schedule_waveform_fetch("trk-x") is False


def test_maybe_schedule_waveform_fetch_gated_off_in_off_mode(monkeypatch):
    from app.scheduler import jobs

    monkeypatch.setattr(jobs, "_waveform_trigger_enabled", True)
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(waveform_source="off"))
    assert jobs.maybe_schedule_waveform_fetch("trk-x") is False


async def test_maybe_schedule_waveform_fetch_runs_in_api_mode(monkeypatch):
    from app.scheduler import jobs

    monkeypatch.setattr(jobs, "_waveform_trigger_enabled", True)
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(waveform_source="api"))
    # inside a running loop with mode api the task is scheduled (existing tests
    # cover the task body; here the gate must not block)
    assert jobs.maybe_schedule_waveform_fetch("trk-x") is True


# --- additive status field ---


async def test_public_status_carries_waveform_source_without_event(db):
    from app.routes import public as public_routes

    res = await public_routes.public_status(db=db)
    assert res["event"] is None
    assert res["waveform_source"] == "daemon"  # D-490: default


async def test_public_status_carries_waveform_source_with_event(db, event):
    from app.routes import public as public_routes

    res = await public_routes.public_status(db=db)
    assert res["event"] is not None
    assert res["waveform_source"] == "daemon"  # D-490: default
