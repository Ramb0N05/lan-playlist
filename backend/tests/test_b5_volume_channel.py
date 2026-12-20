"""B5: /api/public/status volume_percent follows the configured volume channel
(webapi | daemon_os | daemon_spotify), daemon reads on demand with a 5 s in-memory
cache, 50 only as fallback. Daemon calls are mocked (S-03)."""

import asyncio
import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models import AppSetting, PlaybackDevice  # noqa: E402
from app.services import volume  # noqa: E402
from app.services.playback import hash_token  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_volume_cache():
    volume._reset_volume_read_cache()
    yield
    volume._reset_volume_read_cache()


def _fresh_device(db):
    d = PlaybackDevice(name="pc", device_token_hash=hash_token("tok"), last_seen=to_iso(datetime.now(timezone.utc)),
                       spotify_process_status="running", last_report_json=None, restart_on_exit=1,
                       listener_address="127.0.0.1:9753", created_at=to_iso(datetime.now(timezone.utc)))
    db.add(d)
    db.commit()
    return d


def _set_channel(db, channel):
    db.add(AppSetting(key="volume_channel", value=channel))
    db.commit()


def _run(coro):
    return asyncio.run(coro)


def test_b5_webapi_channel_uses_watchdog_value(db):
    _set_channel(db, "webapi")
    assert _run(volume.current_volume_percent(db, {"volume_percent": 73})) == 73
    # no watchdog value -> fallback 50
    assert _run(volume.current_volume_percent(db, {})) == 50


def test_b5_daemon_os_channel_queries_get_device_volume(db, monkeypatch):
    device = _fresh_device(db)
    _set_channel(db, "daemon_os")
    calls = []

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        calls.append((device_id, action))
        return {"ok": True, "state": {"percent": 41}}

    monkeypatch.setattr(volume, "daemon_action", fake_daemon_action)
    assert _run(volume.current_volume_percent(db, {})) == 41
    assert calls == [(device.id, "get_device_volume")]
    # second call within the 5 s cache -> no new daemon call
    assert _run(volume.current_volume_percent(db, {})) == 41
    assert calls == [(device.id, "get_device_volume")]


def test_b5_daemon_spotify_channel_queries_get_volume(db, monkeypatch):
    device = _fresh_device(db)
    _set_channel(db, "daemon_spotify")

    async def fake_daemon_action(db_, device_id, action, actor_id, args=None, client=None):
        return {"ok": True, "state": {"percent": 66}}

    monkeypatch.setattr(volume, "daemon_action", fake_daemon_action)
    assert _run(volume.current_volume_percent(db, {})) == 66


def test_b5_no_fresh_device_falls_back_to_50(db, monkeypatch):
    _set_channel(db, "daemon_os")  # no device at all

    async def fake_daemon_action(*a, **k):  # must not be called
        raise AssertionError("no device -> no daemon call")

    monkeypatch.setattr(volume, "daemon_action", fake_daemon_action)
    assert _run(volume.current_volume_percent(db, {})) == 50


def test_b5_daemon_error_falls_back_to_50(db, monkeypatch):
    _fresh_device(db)
    _set_channel(db, "daemon_os")

    async def fake_daemon_action(*a, **k):
        return {"ok": False, "error": {"code": "no_audio_server", "message": "..."}}

    monkeypatch.setattr(volume, "daemon_action", fake_daemon_action)
    assert _run(volume.current_volume_percent(db, {})) == 50



