"""Daemon tests with platform mocks (ANF-100..108). No real OS calls, no real HTTP to the app."""

import os
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from daemon.config import DaemonConfig  # noqa: E402
from daemon import supervisor  # noqa: E402
from daemon.listener import create_listener  # noqa: E402


class FakeConfig:
    app_url = "http://app.test"
    device_token = "test-token"
    spotify_executable_path = "/usr/bin/spotify"
    restart_on_exit = True
    listener_port = 9753
    heartbeat_interval_sec = 30


class FakeControl:
    def __init__(self):
        self.calls = []

    def play(self):
        self.calls.append("play")
        return True

    def pause(self):
        self.calls.append("pause")
        return True

    def set_volume(self, percent):
        self.calls.append(("volume", percent))
        return True

    def get_state(self):
        return {"playing": True, "title": "Song", "artist": "Artist"}


class FakeDevices:
    def list_devices(self):
        return [{"id": "sink1", "name": "Speaker", "is_default": True}]

    def set_default_device(self, device_id):
        self.device_id = device_id
        return True


@pytest.fixture()
def listener_client():
    config = FakeConfig()
    app = create_listener(config, FakeControl(), FakeDevices())
    return TestClient(app), config


def test_command_without_token_rejected(listener_client):
    client, _ = listener_client
    r = client.post("/command", json={"command": "play"})
    assert r.status_code == 401  # ANF-106


def test_command_with_wrong_token_rejected(listener_client):
    client, _ = listener_client
    r = client.post("/command", json={"command": "play"}, headers={"X-Device-Token": "wrong"})
    assert r.status_code == 401


def test_play_command_with_token(listener_client):
    client, config = listener_client
    r = client.post("/command", json={"command": "play", "args": {}}, headers={"X-Device-Token": config.device_token})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["state"]["playing"] is True


def test_volume_command_clamps_and_forwards(listener_client):
    client, config = listener_client
    control = FakeControl()
    app = create_listener(config, control, FakeDevices())
    c = TestClient(app)
    r = c.post("/command", json={"command": "volume", "args": {"percent": 250}}, headers={"X-Device-Token": config.device_token})
    assert r.json()["ok"] is True
    assert control.calls == [("volume", 250)]


def test_list_devices_returns_array_with_default(listener_client):
    client, config = listener_client
    r = client.post("/command", json={"command": "list_devices", "args": {}}, headers={"X-Device-Token": config.device_token})
    body = r.json()
    assert body["ok"] is True
    assert body["state"]["devices"][0]["is_default"] is True  # ANF-105


def test_set_device_only_on_command(listener_client):
    client, config = listener_client
    devices = FakeDevices()
    app = create_listener(config, FakeControl(), devices)
    c = TestClient(app)
    r = c.post("/command", json={"command": "set_device", "args": {"device_id": "sink1"}}, headers={"X-Device-Token": config.device_token})
    assert r.json()["ok"] is True
    assert devices.device_id == "sink1"


def test_unknown_command_rejected(listener_client):
    client, config = listener_client
    r = client.post("/command", json={"command": "rm_rf", "args": {}}, headers={"X-Device-Token": config.device_token})
    assert r.json()["ok"] is False


def test_supervision_restarts_client_when_configured(monkeypatch):
    monkeypatch.setattr(supervisor, "spotify_running", lambda: False)
    started = {"n": 0}

    def fake_start(path, uri=None):
        started["n"] += 1
        return True

    monkeypatch.setattr(supervisor, "start_client", fake_start)
    config = FakeConfig()
    status = supervisor.supervise_tick(config)
    assert status == "restarted"
    assert started["n"] == 1  # ANF-101


def test_supervision_leaves_client_stopped_without_flag(monkeypatch):
    monkeypatch.setattr(supervisor, "spotify_running", lambda: False)
    monkeypatch.setattr(supervisor, "start_client", lambda *a, **k: False)
    config = FakeConfig()
    config.restart_on_exit = False
    assert supervisor.supervise_tick(config) == "stopped"


def test_config_requires_env(monkeypatch):
    monkeypatch.delenv("DAEMON_APP_URL", raising=False)
    monkeypatch.delenv("DAEMON_DEVICE_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        DaemonConfig.from_env()  # ANF-108: clear red error


def test_config_from_env(monkeypatch):
    monkeypatch.setenv("DAEMON_APP_URL", "http://192.168.1.10:8000")
    monkeypatch.setenv("DAEMON_DEVICE_TOKEN", "tok")
    cfg = DaemonConfig.from_env()
    assert cfg.listener_port == 9753
    assert cfg.heartbeat_interval_sec == 30  # NFR-006


async def test_heartbeat_posts_to_app_with_token():
    from daemon.heartbeat import send_heartbeat

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["token"] = request.headers.get("X-Device-Token")
        captured["body"] = request.read().decode()
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    import daemon.heartbeat as hb

    original = httpx.AsyncClient

    class PatchedClient(original):
        def __init__(self, *a, **kw):
            kw["transport"] = transport
            super().__init__(*a, **kw)

    hb.httpx.AsyncClient = PatchedClient
    try:
        result = await send_heartbeat(FakeConfig(), FakeControl(), FakeDevices(), "running")
    finally:
        hb.httpx.AsyncClient = original
    assert result["ok"] is True
    assert captured["url"] == "http://app.test/api/device/heartbeat"
    assert captured["token"] == "test-token"
    assert "listener_address" in captured["body"]  # ANF-107


def test_config_from_toml(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        'app_url = "http://app.test:8000"\n'
        'device_token = "toml-token"\n'
        'spotify_executable_path = "/usr/bin/spotify"\n'
        'restart_on_exit = true\n'
        'listener_port = 9999\n'
        'heartbeat_interval_sec = 15\n'
    )
    monkeypatch.setenv("DAEMON_CONFIG", str(cfg_file))
    monkeypatch.delenv("DAEMON_APP_URL", raising=False)
    monkeypatch.delenv("DAEMON_DEVICE_TOKEN", raising=False)
    cfg = DaemonConfig.from_env()
    assert cfg.app_url == "http://app.test:8000"
    assert cfg.device_token == "toml-token"
    assert cfg.listener_port == 9999
    assert cfg.heartbeat_interval_sec == 15
    assert cfg.restart_on_exit is True


def test_config_env_fallback_still_works(monkeypatch):
    monkeypatch.delenv("DAEMON_CONFIG", raising=False)
    monkeypatch.setenv("DAEMON_APP_URL", "http://env.test")
    monkeypatch.setenv("DAEMON_DEVICE_TOKEN", "env-token")
    cfg = DaemonConfig.from_env()
    assert cfg.device_token == "env-token"


def test_open_playlist_routes_uri_to_running_client(monkeypatch):
    from daemon import listener, supervisor

    monkeypatch.setattr(supervisor, "spotify_running", lambda: True)
    calls = []

    class FakePopen:
        def __init__(self, args, **kw):
            calls.append(args)

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    cfg = FakeConfig()
    cfg.spotify_executable_path = "/usr/bin/spotify"
    assert listener._open_playlist(cfg, "spotify:playlist:abc") is True
    assert calls == [["/usr/bin/spotify", "spotify:playlist:abc"]]


def test_open_playlist_starts_client_when_not_running(monkeypatch):
    from daemon import listener, supervisor

    monkeypatch.setattr(supervisor, "spotify_running", lambda: False)
    started = {}

    def fake_start(path, uri=None):
        started["uri"] = uri
        return True

    monkeypatch.setattr(supervisor, "start_client", fake_start)
    cfg = FakeConfig()
    assert listener._open_playlist(cfg, "spotify:playlist:abc") is True
    assert started["uri"] == "spotify:playlist:abc"


def test_version_read_only_from_version_file():
    from pathlib import Path

    from daemon.version import get_version

    expected = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()
    assert get_version() == expected
    assert expected != "0.0.0-unknown"


def test_listener_app_carries_version():
    from daemon.listener import create_listener
    from daemon.version import get_version

    app = create_listener(FakeConfig(), FakeControl(), FakeDevices())
    assert app.version == get_version()


def test_mpris_call_falls_back_to_dbus_python(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", True)
    calls = {}

    class FakeProps:
        def Get(self, iface, prop):
            calls["get"] = (iface, prop)
            return "Playing"

    class FakeObj:
        pass

    class FakeBus:
        def get_object(self, name, path):
            calls["obj"] = (name, path)
            return FakeObj()

    import types

    fake_dbus = types.ModuleType("dbus")
    fake_dbus.SessionBus = lambda: FakeBus()
    fake_dbus.Interface = lambda obj, iface: FakeProps() if iface == "org.freedesktop.DBus.Properties" else None
    monkeypatch.setitem(__import__("sys").modules, "dbus", fake_dbus)
    monkeypatch.setattr(control, "dbus", fake_dbus, raising=False)
    assert control._mpris_call("org.mpris.MediaPlayer2.Player.PlaybackStatus") == "Playing"
    assert calls["get"] == ("org.mpris.MediaPlayer2.Player", "PlaybackStatus")


def test_mpris_call_raises_without_any_binding(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    with __import__("pytest").raises(RuntimeError):
        control._mpris_call("Play")
