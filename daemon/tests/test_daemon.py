"""Daemon tests with platform mocks (ANF-100..108). No real OS calls, no real HTTP to the app."""

import asyncio
import logging
import os
import subprocess
import sys
import time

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
    heartbeat_interval_sec = 1.0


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
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: False)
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
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: False)
    monkeypatch.setattr(supervisor, "start_client", lambda *a, **k: False)
    config = FakeConfig()
    config.restart_on_exit = False
    assert supervisor.supervise_tick(config) == "stopped"


def _isolated_cwd(monkeypatch, tmp_path):
    """D-621: config comes from ./lan-playlist-daemon.toml in the cwd; isolate the
    fixed search paths by chdir-ing into an empty tmp dir and pointing HOME there."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def _write_toml(monkeypatch, tmp_path, extra: str = "") -> None:
    """D-621: TOML-only config - write ./lan-playlist-daemon.toml into the cwd."""
    _isolated_cwd(monkeypatch, tmp_path)
    (tmp_path / "lan-playlist-daemon.toml").write_text(
        'app_url = "http://app.test:8000"\ndevice_token = "toml-token"\n' + extra
    )


def test_config_requires_toml(monkeypatch, tmp_path):
    _isolated_cwd(monkeypatch, tmp_path)
    with pytest.raises(SystemExit):
        DaemonConfig.from_toml()  # ANF-108: clear red error


def test_config_from_toml_defaults(monkeypatch, tmp_path):
    _isolated_cwd(monkeypatch, tmp_path)
    (tmp_path / "lan-playlist-daemon.toml").write_text(
        'app_url = "http://192.168.1.10:8000"\ndevice_token = "tok"\n'
    )
    cfg = DaemonConfig.from_toml()
    assert cfg.listener_port == 9753
    assert cfg.heartbeat_interval_sec == 1.0  # NFR-006: default 1 s (PLA-010)


def test_config_env_vars_are_ignored(monkeypatch, tmp_path):
    """D-621/ENV-1: DAEMON_* environment variables are never read - neither as
    fallback for missing keys nor as an override of TOML values."""
    _isolated_cwd(monkeypatch, tmp_path)
    monkeypatch.setenv("DAEMON_APP_URL", "http://env.test")
    monkeypatch.setenv("DAEMON_DEVICE_TOKEN", "env-token")
    monkeypatch.setenv("DAEMON_LISTENER_PORT", "1111")
    # no TOML file -> env vars do not rescue the startup
    with pytest.raises(SystemExit):
        DaemonConfig.from_toml()
    # TOML file present -> env vars do not override it
    (tmp_path / "lan-playlist-daemon.toml").write_text(
        'app_url = "http://toml.test"\ndevice_token = "toml-token"\n'
    )
    cfg = DaemonConfig.from_toml()
    assert cfg.app_url == "http://toml.test"
    assert cfg.device_token == "toml-token"
    assert cfg.listener_port == 9753  # not 1111 from the env var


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
        result = await send_heartbeat(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=True)
    finally:
        hb.httpx.AsyncClient = original
    assert result["ok"] is True
    assert captured["url"] == "http://app.test/api/device/heartbeat"
    assert captured["token"] == "test-token"
    assert "listener_address" in captured["body"]  # ANF-107


def test_config_from_toml(tmp_path, monkeypatch):
    _isolated_cwd(monkeypatch, tmp_path)
    (tmp_path / "lan-playlist-daemon.toml").write_text(
        'app_url = "http://app.test:8000"\n'
        'device_token = "toml-token"\n'
        'spotify_executable_path = "/usr/bin/spotify"\n'
        'restart_on_exit = true\n'
        'listener_port = 9999\n'
        'heartbeat_interval_sec = 15\n'
    )
    cfg = DaemonConfig.from_toml()
    assert cfg.app_url == "http://app.test:8000"
    assert cfg.device_token == "toml-token"
    assert cfg.listener_port == 9999
    assert cfg.heartbeat_interval_sec == 15
    assert cfg.restart_on_exit is True


def test_config_search_order_cwd_first(tmp_path, monkeypatch):
    """D-621/ENV-2: ./lan-playlist-daemon.toml in the cwd wins over the user config
    path (~/.config/lan-playlist-daemon/config.toml)."""
    _isolated_cwd(monkeypatch, tmp_path)
    user_cfg = tmp_path / ".config" / "lan-playlist-daemon"
    user_cfg.mkdir(parents=True)
    (user_cfg / "config.toml").write_text('app_url = "http://user.test"\ndevice_token = "user"\n')
    (tmp_path / "lan-playlist-daemon.toml").write_text('app_url = "http://cwd.test"\ndevice_token = "cwd"\n')
    cfg = DaemonConfig.from_toml()
    assert cfg.app_url == "http://cwd.test"
    assert cfg.device_token == "cwd"


class FakeControlOpenUri:
    """MOD-370: records open_uri calls; get_state reports playing after a successful open."""

    def __init__(self, fail_for=()):
        self.opened = []
        self.fail_for = set(fail_for)
        self.played = 0

    def open_uri(self, uri):
        self.opened.append(uri)
        return uri not in self.fail_for

    def get_state(self):
        return {"playing": True, "title": "Song", "artist": "A", "position_ms": 0}

    def play(self):
        self.played += 1
        return True


def test_open_playlist_uses_mpris_openuri_track_context_on_linux(monkeypatch):
    from daemon import listener, supervisor

    monkeypatch.setattr(listener.sys, "platform", "linux")
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: True)
    monkeypatch.setattr(listener.time, "sleep", lambda s: None)
    ctl = FakeControlOpenUri()
    cfg = FakeConfig()
    ok, err = listener._open_playlist(cfg, ctl, "spotify:playlist:abc", "spotify:track:t1?context=spotify:playlist:abc")
    assert (ok, err) == (True, None)
    assert ctl.opened == ["spotify:track:t1?context=spotify:playlist:abc"]


def test_open_playlist_falls_back_to_plain_playlist_uri(monkeypatch):
    from daemon import listener, supervisor

    monkeypatch.setattr(listener.sys, "platform", "linux")
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: True)
    monkeypatch.setattr(listener.time, "sleep", lambda s: None)
    track_uri = "spotify:track:t1?context=spotify:playlist:abc"
    ctl = FakeControlOpenUri(fail_for={track_uri})
    cfg = FakeConfig()
    ok, err = listener._open_playlist(cfg, ctl, "spotify:playlist:abc", track_uri)
    assert (ok, err) == (True, None)
    assert ctl.opened == [track_uri, "spotify:playlist:abc"]
    assert ctl.played == 1  # Play after the plain playlist OpenUri


def test_open_playlist_open_uri_failure_returns_error_code(monkeypatch):
    from daemon import listener, supervisor

    monkeypatch.setattr(listener.sys, "platform", "linux")
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: True)
    monkeypatch.setattr(listener.time, "sleep", lambda s: None)
    ctl = FakeControlOpenUri(fail_for={"spotify:playlist:abc", "spotify:track:t1?context=spotify:playlist:abc"})
    cfg = FakeConfig()
    ok, err = listener._open_playlist(cfg, ctl, "spotify:playlist:abc", "spotify:track:t1?context=spotify:playlist:abc")
    assert ok is False and err == "open_uri_failed"


def test_open_playlist_no_uri(monkeypatch):
    from daemon import listener

    cfg = FakeConfig()
    assert listener._open_playlist(cfg, FakeControlOpenUri(), None) == (False, "no_uri")


def test_open_playlist_windows_hands_uri_to_running_client(monkeypatch):
    from daemon import listener, supervisor

    monkeypatch.setattr(listener.sys, "platform", "win32")
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: True)
    calls = []

    class FakePopen:
        def __init__(self, args, **kw):
            calls.append(args)

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    cfg = FakeConfig()
    cfg.spotify_executable_path = r"C:\Apps\Spotify\Spotify.exe"
    ok, err = listener._open_playlist(cfg, FakeControlOpenUri(), "spotify:playlist:abc")
    assert (ok, err) == (True, None)
    assert calls == [[r"C:\Apps\Spotify\Spotify.exe", "spotify:playlist:abc"]]


def test_open_playlist_starts_client_when_not_running(monkeypatch):
    from daemon import listener, supervisor

    monkeypatch.setattr(listener.sys, "platform", "linux")
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: False)
    started = {}

    def fake_start(path, uri=None):
        started["uri"] = uri
        return True

    monkeypatch.setattr(supervisor, "start_client", fake_start)
    cfg = FakeConfig()
    ok, err = listener._open_playlist(cfg, FakeControlOpenUri(), "spotify:playlist:abc")
    assert (ok, err) == (True, None)
    assert started["uri"] == "spotify:playlist:abc"


def test_open_playlist_no_active_session_error_code(monkeypatch):
    from daemon import listener, supervisor

    monkeypatch.setattr(listener.sys, "platform", "linux")
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: False)

    def fake_start(path, uri=None):
        supervisor.last_start_error = "no_active_session"
        return False

    monkeypatch.setattr(supervisor, "start_client", fake_start)
    cfg = FakeConfig()
    ok, err = listener._open_playlist(cfg, FakeControlOpenUri(), "spotify:playlist:abc")
    assert ok is False and err == "no_active_session"


def test_linux_open_uri_cli_stage_signatures():
    from daemon.control import linux as control

    stages = dict(control._cli_open_uri_stages("spotify:playlist:x"))
    assert stages["busctl"][-2:] == ("s", "spotify:playlist:x")
    assert stages["gdbus"][-1] == "spotify:playlist:x"
    assert stages["dbus-send"][-1] == "string:spotify:playlist:x"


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
    monkeypatch.setattr(control.shutil, "which", lambda tool: None)  # MOD-030: no CLI tools either
    with __import__("pytest").raises(RuntimeError):
        control._mpris_call("Play")


# --- PLA-010: heartbeat_interval_sec default 1 s, range 0.5..30, float ---


def test_config_heartbeat_default_is_one_second(monkeypatch, tmp_path):
    _write_toml(monkeypatch, tmp_path)
    cfg = DaemonConfig.from_toml()
    assert cfg.heartbeat_interval_sec == 1.0


def test_config_heartbeat_rejects_out_of_range(monkeypatch, tmp_path):
    _write_toml(monkeypatch, tmp_path, "heartbeat_interval_sec = 0.3\n")
    with pytest.raises(SystemExit) as exc:
        DaemonConfig.from_toml()
    assert exc.value.code == 2
    _write_toml(monkeypatch, tmp_path, "heartbeat_interval_sec = 31\n")
    with pytest.raises(SystemExit):
        DaemonConfig.from_toml()


def test_config_heartbeat_accepts_float_boundaries(monkeypatch, tmp_path):
    _write_toml(monkeypatch, tmp_path, "heartbeat_interval_sec = 0.5\n")
    assert DaemonConfig.from_toml().heartbeat_interval_sec == 0.5
    _write_toml(monkeypatch, tmp_path, "heartbeat_interval_sec = 30\n")
    assert DaemonConfig.from_toml().heartbeat_interval_sec == 30.0
    _write_toml(monkeypatch, tmp_path, "heartbeat_interval_sec = 2.5\n")
    assert DaemonConfig.from_toml().heartbeat_interval_sec == 2.5


def test_config_heartbeat_rejects_non_numeric(monkeypatch, tmp_path):
    _write_toml(monkeypatch, tmp_path, 'heartbeat_interval_sec = "abc"\n')
    with pytest.raises(SystemExit) as exc:
        DaemonConfig.from_toml()
    assert exc.value.code == 2


# --- PLA-011/PLA-012: heartbeat loop (immediate beat, throttle, heavy split) ---


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = start

    def monotonic(self):
        return self.t

    async def sleep(self, seconds):
        self.t += seconds
        await asyncio.sleep(0)  # yield so the driver coroutine can run


class ScriptedControl:
    """get_state driven by the fake clock: playing flips at flip_t, title at title_t."""

    def __init__(self, clock, flip_t=None, title_t=None):
        self.clock = clock
        self.flip_t = flip_t
        self.title_t = title_t

    def get_state(self):
        playing = self.clock.t < self.flip_t if self.flip_t is not None else True
        title = "B" if self.title_t is not None and self.clock.t >= self.title_t else "A"
        return {"playing": playing, "title": title, "artist": "Artist", "position_ms": 1234}


async def _drive_loop(clock, sends, cfg, control, max_beats, max_steps=10000):
    from daemon.heartbeat import heartbeat_loop

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "include_heavy": include_heavy, "playback": playback})
        return {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(cfg, control, FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic)
    )
    try:
        for _ in range(max_steps):
            if len(sends) >= max_beats:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


async def test_immediate_beat_on_play_change_within_250ms():
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 30.0
    control = ScriptedControl(clock, flip_t=1000.5)  # change 0.5 s after the first beat
    sends = []
    await _drive_loop(clock, sends, cfg, control, max_beats=2)
    assert len(sends) == 2
    gap = sends[1]["t"] - sends[0]["t"]
    assert gap <= 0.75 and gap < cfg.heartbeat_interval_sec  # immediate, not after 30 s (PLA-011)
    assert sends[1]["playback"]["playing"] is False


async def test_two_changes_within_250ms_produce_only_one_beat():
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 30.0
    # playing flips at 1000.1, title changes at 1000.2: both inside the 250 ms throttle window
    control = ScriptedControl(clock, flip_t=1000.1, title_t=1000.2)
    sends = []
    await _drive_loop(clock, sends, cfg, control, max_beats=2)
    assert len(sends) == 2
    extra = [s for s in sends if s["t"] > sends[0]["t"] and s["t"] <= 1000.3]
    assert len(extra) == 1  # throttled to a single beat (PLA-011)


async def test_light_beats_omit_heavy_fields_29_of_30():
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 1.0
    sends = []
    await _drive_loop(clock, sends, cfg, ScriptedControl(clock), max_beats=30)
    assert len(sends) == 30
    heavy = [s for s in sends if s["include_heavy"]]
    assert len(heavy) == 1  # only the first of 30 beats carries the device list (PLA-012)
    assert all(s["playback"]["position_ms"] == 1234 for s in sends)  # light beat still has playback+position


async def test_heavy_beat_on_listener_address_change(monkeypatch):
    import daemon.heartbeat as hb

    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 1.0
    ips = iter(["10.0.0.5", "10.0.0.5", "10.0.0.9", "10.0.0.9", "10.0.0.9"])
    monkeypatch.setattr(hb, "lan_ip", lambda: next(ips))
    sends = []
    await _drive_loop(clock, sends, cfg, ScriptedControl(clock), max_beats=3)
    assert sends[0]["include_heavy"] is True  # first beat
    assert sends[1]["include_heavy"] is False
    assert sends[2]["include_heavy"] is True  # listener address changed (PLA-012)


async def test_heavy_beat_requested_via_409(monkeypatch):
    import daemon.heartbeat as hb

    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 1.0
    sends = []
    calls = {"n": 0}

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        calls["n"] += 1
        sends.append({"t": clock.t, "include_heavy": include_heavy})
        if calls["n"] == 1:
            return {"error": {"code": "heavy_payload_requested", "message": "schweres Payload anfordern"}}
        return {"ok": True}

    task = asyncio.ensure_future(
        hb.heartbeat_loop(cfg, ScriptedControl(clock), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 2:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    assert sends[0]["include_heavy"] is True  # beat 1 is the 30th-cadence beat anyway
    assert sends[1]["include_heavy"] is True  # 409 requested heavy payload (PLA-012)


async def test_heartbeat_loop_waveform_resets_ack_on_track_change():
    # D-480: song A was acked up to block 1000 and still has an unacked sample at block
    # 1800; song B starts at block 0. Without the reset, samples_since(1000) would never
    # deliver B's small indices and A's unconfirmed sample could land in B's row.
    from daemon.heartbeat import heartbeat_loop

    clock = FakeClock()

    class FlipControl:
        def get_state(self):
            if clock.t < 1001.5:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": 180000}
            return {"playing": True, "title": "B", "artist": "Y", "position_ms": 500}

    class StubCapture:
        def __init__(self):
            self.pending = {1800: [0.9, 0.9]}  # unacked sample of song A at its last block (D-484: pair)
            self.discarded = 0
            self.requested = False
            self.loopback_available = True
            self.playback = None
            self.output_latency_ms = 0.0  # D-538

        def set_output_latency_ms(self, ms):
            self.output_latency_ms = ms  # D-538

        def sync_playback(self, playback):
            self.playback = playback

        def set_anchor(self, position_ms, monotonic_ts=None):
            pass  # D-501: anchor handled by the real capture; not needed here

        def invalidate_anchor(self):
            pass  # D-501

        def set_requested(self, requested):
            self.requested = requested

        def ensure_started(self):
            pass

        def samples_since(self, ack_max):
            return [[k, self.pending[k]] for k in sorted(self.pending) if k > ack_max]

        def ack(self, max_idx):
            for k in [k for k in self.pending if k <= max_idx]:
                del self.pending[k]

        def discard_pending(self):
            self.discarded += 1
            self.pending.clear()

        def take_pending_as_prev(self):  # D-545: pending moves to the prev buffer instead
            self.prev = dict(self.pending)
            self.pending.clear()

        def prev_samples(self):  # D-545
            return [[k, self.prev[k]] for k in sorted(getattr(self, "prev", {}))]

        def ack_prev(self):  # D-545
            self.prev = {}

        def analysis(self):
            return {"track_key": None, "track_mode": None, "bpm": None}  # D-519: stub has no evaluated values

        def final_analysis(self):
            return {"track_key": None, "track_mode": None, "bpm": None}  # D-524

        def reset_analysis(self):
            pass  # D-519

        def set_target_blocks(self, blocks):
            self.targets = blocks

    cap = StubCapture()
    sends = []
    reqA = {"spotify_track_id": "A", "duration_ms": 200000}
    reqB = {"spotify_track_id": "B", "duration_ms": 100000}
    responses = [
        {"ok": True, "waveform_ack": 1000, "waveform_record_requested": reqA},  # beat 0 (A): ack 1000 -> 1800 stays unacked
        {"ok": True, "waveform_record_requested": reqA},  # beat 1 (A, t=1000.5, D-502 0.5 s cadence): no ack
        {"ok": True, "waveform_record_requested": reqA},  # beat 2 (A, t=1001.0)
        {"ok": True, "waveform_ack_prev": True, "waveform_record_requested": reqB},  # beat 3 (B at t=1001.5): track change -> prev split + reset
        {"ok": True, "waveform_record_requested": reqB},  # beat 4 (B, t=1002.0)
    ]

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback, **kwargs})
        idx = len(sends) - 1
        if idx == 3:
            cap.pending = {0: [0.4, 0.4], 1: [0.5, 0.5]}  # capture thread ingested B's blocks 0 and 1
        return responses[idx] if idx < len(responses) else {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), FlipControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 5:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    # D-591: transport is gated on PLAYING only (no request gate in the daemon) - beat 0
    # already carries A's unacked sample
    assert sends[0]["waveform_samples"] == [[1800, [0.9, 0.9]]]
    assert sends[1]["waveform_samples"] == [[1800, [0.9, 0.9]]]  # A's unacked sample sent while A plays
    assert sends[2]["waveform_samples"] == [[1800, [0.9, 0.9]]]  # still unacked (ack stayed 1000), beat 2 still A (flip at 1001.5)
    assert cap.discarded == 0  # D-545: the track change no longer discards - pending moves to the prev buffer
    assert "waveform_samples" not in sends[3]  # change beat: regular field empty (reset), the tail rides as prev
    assert sends[3]["waveform_samples_prev"] == [[1800, [0.9, 0.9]]]  # D-545: A's unacked end block on the change beat
    assert cap.prev == {}  # waveform_ack_prev in the beat-3 response emptied the prev buffer
    assert "waveform_samples_prev" not in sends[4]  # acked -> not resent
    assert sends[4]["waveform_samples"] == [[0, [0.4, 0.4]], [1, [0.5, 0.5]]]  # B delivers small indices despite the old ack 1000


async def test_d640_stale_waveform_ack_in_change_beat_response_is_ignored():
    # D-640: with WAVEFORM_ACK_MODE=lazy the backend acks the PREVIOUS beat's batch in the
    # current response - on the beat that observes the track change that slot belongs to
    # the OLD track, so its waveform_ack (e.g. 1800) is an index on the OLD raster. The daemon
    # must ignore it: last_waveform_ack stays -1 and capture.ack() must NOT delete the new
    # track's blocks 0..1 from _pending; the next beat still transports them.
    from daemon.heartbeat import heartbeat_loop

    clock = FakeClock()

    class FlipControl:
        def get_state(self):
            if clock.t < 1001.5:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": 180000}
            return {"playing": True, "title": "B", "artist": "Y", "position_ms": 500}

    class StubCapture:
        def __init__(self):
            self.pending = {1800: [0.9, 0.9]}  # unacked sample of song A at its last block (D-484: pair)
            self.prev = {}
            self.discarded = 0
            self.requested = False
            self.loopback_available = True
            self.playback = None
            self.output_latency_ms = 0.0  # D-538

        def set_output_latency_ms(self, ms):
            self.output_latency_ms = ms  # D-538

        def sync_playback(self, playback):
            self.playback = playback

        def set_anchor(self, position_ms, monotonic_ts=None):
            pass  # D-501: anchor handled by the real capture; not needed here

        def invalidate_anchor(self):
            pass  # D-501

        def set_requested(self, requested):
            self.requested = requested

        def ensure_started(self):
            pass

        def samples_since(self, ack_max):
            return [[k, self.pending[k]] for k in sorted(self.pending) if k > ack_max]

        def ack(self, max_idx):
            for k in [k for k in self.pending if k <= max_idx]:
                del self.pending[k]

        def discard_pending(self):
            self.discarded += 1
            self.pending.clear()

        def take_pending_as_prev(self):  # D-545: pending moves to the prev buffer instead
            self.prev = dict(self.pending)
            self.pending.clear()

        def prev_samples(self):  # D-545
            return [[k, self.prev[k]] for k in sorted(getattr(self, "prev", {}))]

        def ack_prev(self):  # D-545
            self.prev = {}

        def analysis(self):
            return {"track_key": None, "track_mode": None, "bpm": None}  # D-519: stub has no evaluated values

        def final_analysis(self):
            return {"track_key": None, "track_mode": None, "bpm": None}  # D-524

        def reset_analysis(self):
            pass  # D-519

        def set_target_blocks(self, blocks):
            self.targets = blocks

    cap = StubCapture()
    sends = []
    reqA = {"spotify_track_id": "A", "duration_ms": 200000}
    reqB = {"spotify_track_id": "B", "duration_ms": 100000}
    responses = [
        {"ok": True, "waveform_ack": 1000, "waveform_record_requested": reqA},  # beat 0 (A): ack 1000 -> 1800 stays unacked
        {"ok": True, "waveform_record_requested": reqA},  # beat 1 (A)
        {"ok": True, "waveform_record_requested": reqA},  # beat 2 (A)
        # beat 3 (B at t=1001.5): track change -> reset; the stale lazy ack of A's last
        # batch (old raster index 1800) rides with this response and MUST be ignored
        {"ok": True, "waveform_ack": 1800, "waveform_ack_prev": True, "waveform_record_requested": reqB},
        {"ok": True, "waveform_record_requested": reqB},  # beat 4 (B)
    ]

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback, **kwargs})
        idx = len(sends) - 1
        if idx == 3:
            cap.pending = {0: [0.4, 0.4], 1: [0.5, 0.5]}  # capture thread ingested B's blocks 0 and 1
        return responses[idx] if idx < len(responses) else {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), FlipControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 5:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    # D-640: the stale ack 1800 from the change-beat response must not delete B's blocks...
    assert cap.pending == {0: [0.4, 0.4], 1: [0.5, 0.5]}, f"D-640: stale old-raster ack deleted the new track's blocks: {cap.pending}"
    # ...so the beat after the change still transports B from block index 0
    assert sends[4]["waveform_samples"] == [[0, [0.4, 0.4]], [1, [0.5, 0.5]]], f"D-640: B's blocks must still be sent after the stale ack: {sends[4].get('waveform_samples')}"


async def test_d545_prev_batch_resent_until_ack_and_acks_stay_track_separate():
    # D-545: without waveform_ack_prev the prev batch is resent on every beat; the
    # regular waveform_ack applies only to the new track's pending (ack collision in
    # neither direction: ack_prev never clears pending, ack never clears prev)
    from daemon.heartbeat import heartbeat_loop

    clock = FakeClock()

    class FlipControl:
        def get_state(self):
            if clock.t < 1001.5:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": 180000}
            return {"playing": True, "title": "B", "artist": "Y", "position_ms": 500}

    class StubCapture:
        def __init__(self):
            self.pending = {1800: [0.9, 0.9]}  # A's unacked end block
            self.prev = {}
            self.requested = False
            self.loopback_available = True
            self.output_latency_ms = 0.0

        def set_output_latency_ms(self, ms):
            self.output_latency_ms = ms

        def sync_playback(self, playback):
            pass

        def set_anchor(self, position_ms, monotonic_ts=None):
            pass

        def invalidate_anchor(self):
            pass

        def set_requested(self, requested):
            self.requested = requested

        def ensure_started(self):
            pass

        def samples_since(self, ack_max):
            return [[k, self.pending[k]] for k in sorted(self.pending) if k > ack_max]

        def ack(self, max_idx):
            for k in [k for k in self.pending if k <= max_idx]:
                del self.pending[k]

        def discard_pending(self):
            self.pending.clear()

        def take_pending_as_prev(self):
            self.prev = dict(self.pending)
            self.pending.clear()

        def prev_samples(self):
            return [[k, self.prev[k]] for k in sorted(self.prev)]

        def ack_prev(self):
            self.prev.clear()

        def analysis(self):
            return {"track_key": None, "track_mode": None, "bpm": None}

        def final_analysis(self):
            return {"track_key": None, "track_mode": None, "bpm": None}

        def reset_analysis(self):
            pass

        def set_target_blocks(self, blocks):
            pass

    cap = StubCapture()
    sends = []
    reqA = {"spotify_track_id": "A", "duration_ms": 200000}
    reqB = {"spotify_track_id": "B", "duration_ms": 100000}
    responses = [
        {"ok": True, "waveform_record_requested": reqA},  # beat 0 (A)
        {"ok": True, "waveform_record_requested": reqA},  # beat 1 (A): regular samples, no ack yet
        {"ok": True, "waveform_record_requested": reqA},  # beat 2 (A): resent
        {"ok": True, "waveform_record_requested": reqB},  # beat 3 (B): track change -> prev split, NO waveform_ack_prev (lost ack)
        {"ok": True, "waveform_ack": 1, "waveform_ack_prev": True, "waveform_record_requested": reqB},  # beat 4 (B): prev resent + new blocks acked up to 1
        {"ok": True, "waveform_record_requested": reqB},  # beat 5 (B)
    ]

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback, **kwargs})
        idx = len(sends) - 1
        if idx == 3:
            cap.pending = {0: [0.4, 0.4], 1: [0.5, 0.5], 2: [0.6, 0.6]}  # B's blocks captured since the change
        return responses[idx] if idx < len(responses) else {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), FlipControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(10000):
            if len(sends) >= 6:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    assert "waveform_samples_prev" not in sends[0] and "waveform_samples_prev" not in sends[1]
    assert sends[3]["waveform_samples_prev"] == [[1800, [0.9, 0.9]]] and "waveform_samples" not in sends[3]  # change beat: tail as prev, regular empty
    assert sends[4]["waveform_samples_prev"] == [[1800, [0.9, 0.9]]]  # no ack yet -> resent on the next beat
    assert sends[4]["waveform_samples"] == [[0, [0.4, 0.4]], [1, [0.5, 0.5]], [2, [0.6, 0.6]]]  # new track's blocks separate from prev
    # beat 4 response: waveform_ack=1 clears only pending <= 1, waveform_ack_prev clears only prev
    assert sorted(cap.pending) == [2]  # ack(1) hit the new track's pending only
    assert cap.prev == {}  # ack_prev cleared the prev batch
    assert "waveform_samples_prev" not in sends[5]  # acked -> not resent anymore
    assert sends[5]["waveform_samples"] == [[2, [0.6, 0.6]]]  # only the unacked remainder of the new track
    assert all(s.get("waveform_samples") != [[1800, [0.9, 0.9]]] for s in sends[3:])  # no A sample in B's beats


async def test_send_heartbeat_light_payload_has_no_heavy_fields():
    from daemon.heartbeat import send_heartbeat

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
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
    hb._http_client = None  # D-516: force construction through the patched class
    try:
        await send_heartbeat(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False)
    finally:
        if hb._http_client is not None:
            await hb._http_client.aclose()
        hb._http_client = None
        hb.httpx.AsyncClient = original
    assert "playback" in captured["body"] and "spotify_process_status" in captured["body"]
    assert "audio_devices" not in captured["body"] and "listener_address" not in captured["body"]  # PLA-012


# --- PLA-013: MPRIS Position via CLI fallback chain (subprocess mocked) ---


class FakeProc:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


def _patch_run(monkeypatch, outputs):
    """outputs: dict tool-name -> FakeProc or Exception; default FileNotFoundError."""
    from daemon.control import linux as control

    def fake_run(cmd, *a, **kw):
        tool = cmd[0]
        out = outputs.get(tool, FileNotFoundError(tool))
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(control.subprocess, "run", fake_run)


def test_position_chain_busctl_success(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append(cmd[0])
        if cmd[0] == "busctl":
            return FakeProc(0, '   x 53940000\n')
        raise AssertionError("gdbus/dbus-send must not be called after busctl success")

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    assert control.read_position_ms() == 53940
    assert calls == ["busctl"]


def test_position_chain_busctl_fail_gdbus_success(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    _patch_run(monkeypatch, {"busctl": FakeProc(1, "error"), "gdbus": FakeProc(0, "(<int64 102497000>,)\n")})
    assert control.read_position_ms() == 102497


def test_position_chain_busctl_and_gdbus_fail_dbus_send_success(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    _patch_run(
        monkeypatch,
        {
            "busctl": FakeProc(0, "unparseable"),
            "gdbus": FakeProc(0, "no int64 here"),
            "dbus-send": FakeProc(0, '   variant       int64 139445000\n'),
        },
    )
    assert control.read_position_ms() == 139445


def test_position_chain_all_stages_failed_returns_none(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    _patch_run(monkeypatch, {})  # every tool missing
    assert control.read_position_ms() is None  # no exception (PLA-013)


def test_position_chain_stage_switch_logged_once(monkeypatch, caplog):
    import logging as _logging

    from daemon.control import linux as control

    control._position_stage_logged.clear()
    _patch_run(monkeypatch, {"busctl": FakeProc(1, ""), "gdbus": FakeProc(0, "(<int64 5000000>,)")})
    with caplog.at_level(_logging.INFO, logger="daemon.control.linux"):
        assert control.read_position_ms() == 5000
        assert control.read_position_ms() == 5000
    busctl_logs = [r for r in caplog.records if "busctl" in r.getMessage()]
    assert len(busctl_logs) == 1  # logged once per stage, not per beat (PLA-013)


def test_get_state_includes_position_ms(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    monkeypatch.setattr(control, "_mpris_call", lambda method: "Playing" if method.endswith("PlaybackStatus") else {"xesam:title": "Song", "xesam:artist": ["Artist"]})
    _patch_run(monkeypatch, {"busctl": FakeProc(0, "x 212172000")})
    state = control.get_state()
    assert state["playing"] is True
    assert state["title"] == "Song"
    assert state["position_ms"] == 212172


# --- MOD-010: immediate beat on artist change without title change ---


class ArtistFlipControl:
    """Title stays "A", artist flips from "X" to "Y" at flip_t."""

    def __init__(self, clock, flip_t):
        self.clock = clock
        self.flip_t = flip_t

    def get_state(self):
        artist = "Y" if self.clock.t >= self.flip_t else "X"
        return {"playing": True, "title": "A", "artist": artist, "position_ms": 1}


async def test_immediate_beat_on_artist_change_without_title_change():
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 30.0
    control = ArtistFlipControl(clock, flip_t=1000.4)  # artist flips 0.4 s after the first beat, title unchanged
    sends = []
    await _drive_loop(clock, sends, cfg, control, max_beats=2)
    assert len(sends) == 2
    gap = sends[1]["t"] - sends[0]["t"]
    assert gap <= 0.75 and gap < cfg.heartbeat_interval_sec  # immediate beat, 250 ms throttle intact (MOD-010)
    assert sends[1]["playback"]["artist"] == "Y"


async def test_no_beat_when_only_position_changes():
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 1.0

    class PosControl:
        def __init__(self, clock):
            self.clock = clock

        def get_state(self):
            return {"playing": True, "title": "A", "artist": "X", "position_ms": int(self.clock.t * 1000)}

    sends = []
    await _drive_loop(clock, sends, cfg, PosControl(clock), max_beats=2, max_steps=40)
    assert len(sends) == 2
    assert sends[1]["t"] - sends[0]["t"] >= 1.0  # position alone never triggers an immediate beat


# --- MOD-300: pydbus branch uses object path + interface proxy ---


class _FakePydbusIface:
    def __init__(self, props, calls):
        self._props = props
        self._calls = calls

    def __getattr__(self, name):
        if name in self._props:
            return self._props[name]
        def _method(*args):
            self._calls.append(name)
            return None
        return _method


class _FakePydbusProxy:
    def __init__(self, iface):
        self._iface = iface

    def __getitem__(self, iface_name):
        assert iface_name == "org.mpris.MediaPlayer2.Player"
        return self._iface


class _FakePydbusBus:
    def __init__(self, proxy, calls):
        self._proxy = proxy
        self._calls = calls

    def get(self, name, path=None):
        self._calls.append(("get", name, path))
        return self._proxy


def _install_fake_pydbus(monkeypatch, control, props=None, calls=None):
    import sys as _sys
    import types

    calls = calls if calls is not None else []
    iface = _FakePydbusIface(props or {}, calls)
    proxy = _FakePydbusProxy(iface)
    bus = _FakePydbusBus(proxy, calls)
    fake_pydbus = types.ModuleType("pydbus")
    fake_pydbus.SessionBus = lambda: bus
    monkeypatch.setitem(_sys.modules, "pydbus", fake_pydbus)
    monkeypatch.setattr(control, "_HAS_PYDBUS", True)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    monkeypatch.setattr(control.shutil, "which", lambda tool: None)
    return bus, calls


def test_mpris_call_pydbus_uses_object_path_and_iface_proxy(monkeypatch):
    from daemon.control import linux as control

    bus, calls = _install_fake_pydbus(
        monkeypatch,
        control,
        props={"PlaybackStatus": "Playing", "Metadata": {"xesam:title": "Song", "xesam:artist": ["Artist"]}},
    )
    assert control._mpris_call("org.mpris.MediaPlayer2.Player.PlaybackStatus") == "Playing"
    # MOD-300: get() must be called with (name, object path) - the old bare
    # bus.get(name) raised "object does not export any interfaces"
    assert calls == [("get", control.MPRIS_NAME, control.MPRIS_PATH)]
    meta = control._mpris_call("org.mpris.MediaPlayer2.Player.Metadata")
    assert meta["xesam:title"] == "Song"


def test_pydbus_control_commands_and_get_state(monkeypatch):
    from daemon.control import linux as control

    _, calls = _install_fake_pydbus(
        monkeypatch,
        control,
        props={"PlaybackStatus": "Playing", "Metadata": {"xesam:title": "Song", "xesam:artist": ["Artist"]}},
    )
    monkeypatch.setattr(control, "read_position_ms", lambda: 4200)
    assert control.play() is True
    assert control.pause() is True
    assert "Play" in calls and "Pause" in calls  # interface methods on proxy[iface]
    state = control.get_state()
    assert state == {"playing": True, "title": "Song", "artist": "Artist", "position_ms": 4200, "duration_ms": None, "shuffle": False, "loop": None}  # MOD-353 adds duration_ms; D-102 adds shuffle/loop (fake props answer Shuffle=False, LoopStatus unknown -> None)


def test_pydbus_get_without_path_is_gone(monkeypatch):
    # MOD-300 regression: the pydbus branch must never call bus.get(name) without the path
    from daemon.control import linux as control

    bus, calls = _install_fake_pydbus(monkeypatch, control, props={"PlaybackStatus": "Stopped"})
    control._mpris_call("org.mpris.MediaPlayer2.Player.PlaybackStatus")
    assert all(len(c) == 3 and c[2] == control.MPRIS_PATH for c in calls if c[0] == "get")


# --- MOD-310: device_volume command (default output device), spotify_volume removed ---


class FakeControlDeviceVolume:
    def __init__(self):
        self.calls = []

    def play(self):
        return True

    def pause(self):
        return True

    def set_volume(self, percent):
        self.calls.append(("volume", percent))
        return True

    def set_device_volume(self, percent):
        self.calls.append(("device_volume", percent))
        return True

    def get_state(self):
        return {"playing": True, "title": "Song", "artist": "Artist"}


def test_device_volume_command_forwards_percent(listener_client):
    client, config = listener_client
    control = FakeControlDeviceVolume()
    app = create_listener(config, control, FakeDevices())
    c = TestClient(app)
    r = c.post("/command", json={"command": "device_volume", "args": {"percent": 80}}, headers={"X-Device-Token": config.device_token})
    body = r.json()
    assert body["ok"] is True
    assert control.calls == [("device_volume", 80)]  # MOD-310


def test_spotify_volume_command_is_rejected(listener_client):
    client, config = listener_client
    r = client.post("/command", json={"command": "spotify_volume", "args": {"percent": 80}}, headers={"X-Device-Token": config.device_token})
    body = r.json()
    assert body["ok"] is False  # MOD-310: spotify_volume no longer an allowed command
    assert body["error"]["code"] == "unknown_command"


def test_linux_device_volume_uses_default_sink(monkeypatch):
    from daemon.control import linux as control

    calls = []

    def fake_check_output(cmd, *a, **kw):
        calls.append(cmd)
        if cmd[1] == "info":
            return "Server String: PulseAudio"
        if cmd[1] == "get-default-sink":
            return "alsa_output.pci-0000_00_1b.0.analog-stereo\n"
        raise AssertionError(f"unexpected pactl call: {cmd}")

    def fake_check_call(cmd, *a, **kw):
        calls.append(cmd)

    monkeypatch.setattr(control.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(control.subprocess, "check_call", fake_check_call)
    monkeypatch.setattr(control, "_session_env", lambda: None)
    result = control.set_device_volume(65)
    assert result == {"ok": True}
    # MOD-310: get-default-sink -> sink name, then set-sink-volume with that name + percent
    assert ["pactl", "get-default-sink"] in calls
    assert ["pactl", "set-sink-volume", "alsa_output.pci-0000_00_1b.0.analog-stereo", "65%"] in calls


def test_linux_device_volume_clamps_percent(monkeypatch):
    from daemon.control import linux as control

    calls = []

    def fake_check_output(cmd, *a, **kw):
        if cmd[1] == "get-default-sink":
            return "sink0\n"
        return ""

    def fake_check_call(cmd, *a, **kw):
        calls.append(cmd)

    monkeypatch.setattr(control.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(control.subprocess, "check_call", fake_check_call)
    monkeypatch.setattr(control, "_session_env", lambda: None)
    assert control.set_device_volume(250) == {"ok": True}
    assert ["pactl", "set-sink-volume", "sink0", "100%"] in calls


def test_linux_device_volume_no_audio_server(monkeypatch):
    from daemon.control import linux as control

    def fake_check_output(cmd, *a, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(control.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(control, "_session_env", lambda: None)
    result = control.set_device_volume(50)
    assert result["ok"] is False
    assert result["error"]["code"] == "no_audio_server"


def test_windows_device_volume_uses_default_endpoint(monkeypatch):
    import sys as _sys
    import types

    from daemon.control import windows as control

    set_calls = []

    class FakeEndpointVolume:
        def SetMasterVolumeLevelScalar(self, level, ctx):
            set_calls.append(level)

    class FakeDevice:
        EndpointVolume = FakeEndpointVolume()
        FriendlyName = "Lautsprecher"

    fake_pycaw = types.ModuleType("pycaw")
    fake_pycaw_pycaw = types.ModuleType("pycaw.pycaw")
    fake_pycaw_pycaw.AudioUtilities = types.SimpleNamespace(GetSpeakers=lambda: FakeDevice())
    fake_pycaw.pycaw = fake_pycaw_pycaw
    monkeypatch.setitem(_sys.modules, "pycaw", fake_pycaw)
    monkeypatch.setitem(_sys.modules, "pycaw.pycaw", fake_pycaw_pycaw)
    assert control.set_device_volume(30) is True
    assert set_calls == [0.3]  # MOD-310: IAudioEndpointVolume of the default render endpoint (GetSpeakers)


def test_windows_spotify_volume_removed():
    from daemon.control import windows as control

    assert not hasattr(control, "set_spotify_volume")  # MOD-310: spotify_volume removed
    assert not hasattr(control, "SPOTIFY_VOLUME_SUPPORTED")


# --- MOD-330: friendly device names from `pactl list sinks` ---

PACTL_LIST_SINKS = """Sink #0
\tState: RUNNING
\tName: alsa_output.pci-0000_00_1b.0.analog-stereo
\tDescription: Built-in Audio Analog Stereo
\tDriver: module-alsa-card.c
\tProperties:
\t\tdevice.description = "Built-in Audio"
\t\tdevice.product.name = "Built-in Audio"
\t\tdevice.profile.description = "Analog Stereo"
\tPorts:
\t\tanalog-output-speaker: Speakers (priority 10000)
Sink #1
\tState: SUSPENDED
\tName: alsa_output.usb-Logitech_USB_Headset-00.analog-stereo
\tDescription: USB Headset Analog Stereo
\tDriver: module-usb-audio.c
\tProperties:
\t\tdevice.description = "USB Headset"
\t\tdevice.product.name = "USB Headset"
\t\tdevice.profile.description = "Analog Stereo"
"""

PACTL_LIST_SINKS_NO_PROPS = """Sink #2
\tState: IDLE
\tName: alsa_output.pci-0000_00_03.0.hdmi-stereo
\tDescription: HDMI / DisplayPort
\tDriver: module-alsa-card.c
\tProperties:
\t\tdevice.description = "HDMI Output"
Sink #3
\tState: IDLE
\tName: bluez_sink.00_11_22_33_44_55.a2dp_sink
\tDriver: module-bluez5-device.c
"""


def test_linux_list_devices_friendly_names_and_stable_ids(monkeypatch):
    from daemon.devices import linux as devices

    def fake_pactl(*args):
        if args == ("get-default-sink",):
            return "alsa_output.usb-Logitech_USB_Headset-00.analog-stereo\n"
        if args == ("list", "sinks"):
            return PACTL_LIST_SINKS
        raise AssertionError(f"unexpected pactl args: {args}")

    monkeypatch.setattr(devices, "_pactl", fake_pactl)
    result = devices.list_devices()
    assert result[0] == {
        "id": "alsa_output.pci-0000_00_1b.0.analog-stereo",  # MOD-330: stable sink name, not the index
        "name": "Built-in Audio Analog Stereo",  # "{device.product.name} {device.profile.description}"
        "is_default": False,
    }
    assert result[1] == {
        "id": "alsa_output.usb-Logitech_USB_Headset-00.analog-stereo",
        "name": "USB Headset Analog Stereo",
        "is_default": True,
    }


def test_linux_list_devices_falls_back_to_description_then_sink_name(monkeypatch):
    from daemon.devices import linux as devices

    def fake_pactl(*args):
        if args == ("get-default-sink",):
            return "alsa_output.pci-0000_00_03.0.hdmi-stereo\n"
        if args == ("list", "sinks"):
            return PACTL_LIST_SINKS_NO_PROPS
        raise AssertionError(f"unexpected pactl args: {args}")

    monkeypatch.setattr(devices, "_pactl", fake_pactl)
    result = devices.list_devices()
    # no product/profile properties -> device.description
    assert result[0] == {"id": "alsa_output.pci-0000_00_03.0.hdmi-stereo", "name": "HDMI Output", "is_default": True}
    # no properties at all -> sink name
    assert result[1] == {"id": "bluez_sink.00_11_22_33_44_55.a2dp_sink", "name": "bluez_sink.00_11_22_33_44_55.a2dp_sink", "is_default": False}


def test_linux_set_default_device_accepts_sink_name(monkeypatch):
    from daemon.devices import linux as devices

    calls = []

    def fake_pactl(*args):
        calls.append(args)
        if args == ("list", "short", "sink-inputs"):
            return ""
        return ""

    monkeypatch.setattr(devices, "_pactl", fake_pactl)
    monkeypatch.setattr(devices.subprocess, "check_call", lambda cmd, **kw: calls.append(tuple(cmd)))
    assert devices.set_default_device("alsa_output.usb-Logitech_USB_Headset-00.analog-stereo") is True
    assert ("set-default-sink", "alsa_output.usb-Logitech_USB_Headset-00.analog-stereo") in calls  # MOD-330: id == sink name works


def test_windows_list_devices_uses_friendly_name_and_endpoint_id(monkeypatch):
    import sys as _sys
    import types

    from daemon.devices import windows as devices

    class FakeEndpoint:
        def __init__(self, eid, friendly):
            self._id = eid
            self.FriendlyName = friendly

        def GetId(self):
            return self._id

    class FakeCollection:
        def __init__(self, items):
            self._items = items

        def GetCount(self):
            return len(self._items)

        def Item(self, i):
            return self._items[i]

    class FakeEnumerator:
        def EnumAudioEndpoints(self, flow, state):
            return FakeCollection([FakeEndpoint("{0.0.0.00000000}.{aaaa}", "Lautsprecher (Realtek)"), FakeEndpoint("{0.0.0.00000000}.{bbbb}", "Kopfhörer")])

    class FakeSpeakers:
        def GetId(self):
            return "{0.0.0.00000000}.{aaaa}"

    fake_pycaw = types.ModuleType("pycaw")
    fake_pycaw_pycaw = types.ModuleType("pycaw.pycaw")
    fake_pycaw_pycaw.AudioUtilities = types.SimpleNamespace(GetSpeakers=lambda: FakeSpeakers(), CreateDeviceEnumerator=lambda: FakeEnumerator())
    fake_pycaw_pycaw.DEVICE_STATE = types.SimpleNamespace(ACTIVE=types.SimpleNamespace(value=1))
    fake_pycaw_pycaw.IPolicyConfig = object()
    fake_pycaw.pycaw = fake_pycaw_pycaw
    fake_constants = types.ModuleType("pycaw.constants")
    fake_constants.EDataFlow = types.SimpleNamespace(eRender=types.SimpleNamespace(value=0))
    monkeypatch.setitem(_sys.modules, "pycaw", fake_pycaw)
    monkeypatch.setitem(_sys.modules, "pycaw.pycaw", fake_pycaw_pycaw)
    monkeypatch.setitem(_sys.modules, "pycaw.constants", fake_constants)
    result = devices.list_devices()
    assert result == [
        {"id": "{0.0.0.00000000}.{aaaa}", "name": "Lautsprecher (Realtek)", "is_default": True},  # MOD-330: id = endpoint id, name = FriendlyName
        {"id": "{0.0.0.00000000}.{bbbb}", "name": "Kopfhörer", "is_default": False},
    ]


# --- MOD-030: D-Bus variant detection + CLI control fallback ---


def test_detect_dbus_backend_prefers_pydbus(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "_HAS_PYDBUS", True)
    monkeypatch.setattr(control, "_HAS_DBUS", True)
    assert control.detect_dbus_backend() == "pydbus"


def test_detect_dbus_backend_dbus_python(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", True)
    assert control.detect_dbus_backend() == "dbus-python"


def test_detect_dbus_backend_cli_when_no_library(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    monkeypatch.setattr(control.shutil, "which", lambda tool: "/usr/bin/busctl" if tool == "busctl" else None)
    assert control.detect_dbus_backend() == "cli"


def test_detect_dbus_backend_none(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    monkeypatch.setattr(control.shutil, "which", lambda tool: None)
    assert control.detect_dbus_backend() is None


def test_control_via_busctl_when_no_library(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    monkeypatch.setattr(control.shutil, "which", lambda tool: f"/usr/bin/{tool}" if tool == "busctl" else None)
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append(cmd)
        return FakeProc(0, "")

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    assert control.play() is True
    assert control.pause() is True
    assert all(c[0] == "busctl" and c[1:4] == ("--user", "call", control.MPRIS_NAME) for c in calls)
    assert calls[0][-1] == "Play" and calls[1][-1] == "Pause"  # MOD-030


def test_control_cli_fallback_busctl_fails_gdbus_works(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    monkeypatch.setattr(control.shutil, "which", lambda tool: f"/usr/bin/{tool}" if tool in ("busctl", "gdbus") else None)
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append(cmd[0])
        return FakeProc(1, "error") if cmd[0] == "busctl" else FakeProc(0, "")

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    assert control.toggle() is True
    assert calls == ["busctl", "gdbus"]  # busctl failed -> gdbus took over (MOD-030)


def test_no_binding_message_names_both_package_names_and_cause(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    monkeypatch.setattr(control.shutil, "which", lambda tool: None)
    monkeypatch.setattr(control.sys, "prefix", "/opt/lan-playlist-daemon/venv")
    monkeypatch.setattr(control.sys, "base_prefix", "/usr")
    with __import__("pytest").raises(RuntimeError) as exc:
        control._mpris_call("Play")
    msg = str(exc.value)
    assert "python-dbus" in msg and "python3-dbus" in msg  # Arch/CachyOS + Debian package names
    assert "python-gobject" in msg and "python3-gi" in msg
    assert "virtualenv" in msg and "/opt/lan-playlist-daemon/venv" in msg  # diagnosed venv cause (MOD-030)


def test_dbus_backend_name_logged_variant(monkeypatch):
    from daemon import main as daemon_main
    from daemon.control import linux as control

    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", True)
    assert daemon_main.dbus_backend_name(control) == "dbus-python"
    monkeypatch.setattr(control.shutil, "which", lambda tool: None)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    assert daemon_main.dbus_backend_name(control) == "none"

    class NoDbus:
        pass

    assert daemon_main.dbus_backend_name(NoDbus()) == "n/a (platform without D-Bus)"  # Windows control module


# --- MOD-050: client start in the active graphical session ---


def test_loginctl_session_parsing(monkeypatch):
    from daemon import session

    outputs = {
        ("show-seat", "seat0", "-p", "ActiveSession"): "ActiveSession=42\n",
        ("show-session", "42", "-p", "Type", "-p", "Display", "-p", "RuntimePath", "-p", "UID", "-p", "Leader"): (
            "Type=wayland\nDisplay=:1\nRuntimePath=/run/user/1000\nUID=1000\nLeader=1234\n"
        ),
    }
    monkeypatch.setattr(session, "_loginctl", lambda *a: outputs[a])
    sess = session.active_graphical_session()
    assert sess["Id"] == "42" and sess["Type"] == "wayland"
    assert sess["UID"] == "1000" and sess["Leader"] == "1234"  # MOD-110
    assert session.active_session_uid() == 1000  # MOD-110: session user, not the daemon user
    monkeypatch.setattr(session, "_read_proc_environ", lambda pid: {"WAYLAND_DISPLAY": "wayland-1", "XAUTHORITY": "/run/user/1000/Xauthority", "DISPLAY": ":1"})
    env = session.active_graphical_session_env()
    assert env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
    assert env["DISPLAY"] == ":1" and env["WAYLAND_DISPLAY"] == "wayland-1"  # MOD-110: real session values
    assert env["XAUTHORITY"] == "/run/user/1000/Xauthority"  # MOD-110: XWayland cookie of the session user


# --- MOD-110: XAUTHORITY / WAYLAND_DISPLAY from the real session, start as session user ---


def _loginctl_outputs():
    return {
        ("show-seat", "seat0", "-p", "ActiveSession"): "ActiveSession=42\n",
        ("show-session", "42", "-p", "Type", "-p", "Display", "-p", "RuntimePath", "-p", "UID", "-p", "Leader"): (
            "Type=wayland\nDisplay=:1\nRuntimePath=/run/user/1000\nUID=1000\nLeader=1234\n"
        ),
    }


def test_session_env_xauthority_fallback_runtime_file(monkeypatch):
    from daemon import session

    monkeypatch.setattr(session, "_loginctl", lambda *a: _loginctl_outputs()[a])
    monkeypatch.setattr(session, "_read_proc_environ", lambda pid: {})  # leader env without XAUTHORITY
    monkeypatch.setattr(session, "_xwayland_compositor_env_xauthority", lambda uid: None)  # MOD-230: stage 2 empty -> stage 3
    gdm_xauth = session.os.path.join("/run/user/1000", "Xauthority")  # join is platform-dependent (Windows CI)
    monkeypatch.setattr(session.os.path, "exists", lambda p: p == gdm_xauth)  # GDM convention
    monkeypatch.setattr(session.os, "access", lambda p, mode: p == gdm_xauth)  # readable for the session user
    env = session.active_graphical_session_env()
    assert env["XAUTHORITY"] == gdm_xauth  # MOD-110


def test_session_env_wayland_display_from_existing_socket_not_guessed(monkeypatch):
    from daemon import session

    monkeypatch.setattr(session, "_loginctl", lambda *a: _loginctl_outputs()[a])
    monkeypatch.setattr(session, "_read_proc_environ", lambda pid: {})  # no WAYLAND_DISPLAY in leader env
    monkeypatch.setattr(session, "_xwayland_compositor_env_xauthority", lambda uid: None)  # MOD-230: stage 2 empty
    monkeypatch.setattr(session.os, "listdir", lambda p: ["wayland-1", "bus", "pulse"] if p == "/run/user/1000" else [])
    env = session.active_graphical_session_env()
    assert env["WAYLAND_DISPLAY"] == "wayland-1"  # MOD-110: from the session, not the "wayland-0" guess


def test_session_env_wayland_display_unset_when_no_socket(monkeypatch):
    from daemon import session

    monkeypatch.setattr(session, "_loginctl", lambda *a: _loginctl_outputs()[a])
    monkeypatch.setattr(session, "_read_proc_environ", lambda pid: {})
    monkeypatch.setattr(session, "_xwayland_compositor_env_xauthority", lambda uid: None)  # MOD-230: stage 2 empty
    monkeypatch.setattr(session.os, "listdir", lambda p: ["bus"])
    env = session.active_graphical_session_env()
    assert "WAYLAND_DISPLAY" not in env  # MOD-110: never guessed


def test_start_client_runs_as_session_user(monkeypatch):
    from daemon import session, supervisor

    monkeypatch.setattr(session.sys, "platform", "linux")
    monkeypatch.setattr(
        session, "active_graphical_session_env",
        lambda: {"DISPLAY": ":1", "XAUTHORITY": "/run/user/1000/Xauthority", "WAYLAND_DISPLAY": "wayland-1", "XDG_RUNTIME_DIR": "/run/user/1000"},
    )
    monkeypatch.setattr(session, "active_session_uid", lambda: 1000)
    popped = []

    class FakePopen:
        def __init__(self, args, **kw):
            popped.append((args, kw))

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    assert supervisor.start_client("/usr/bin/spotify") is True
    args, kw = popped[0]
    assert kw["user"] == 1000  # MOD-110: child runs as the session user (uid), not the daemon user
    assert kw["env"]["XAUTHORITY"] == "/run/user/1000/Xauthority"
    assert kw["env"]["WAYLAND_DISPLAY"] == "wayland-1"


def test_supervise_tick_throttles_after_two_immediate_crashes(monkeypatch):
    from daemon import supervisor

    supervisor._reset_throttle()
    supervisor._last_start_ok_at = None
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: False)
    starts = {"n": 0}

    def fake_start(path, uri=None):
        starts["n"] += 1
        return True  # Popen ok, but the client dies instantly (Authorization required, ...)

    monkeypatch.setattr(supervisor, "start_client", fake_start)
    cfg = FakeConfig()
    assert supervisor.supervise_tick(cfg) == "restarted"  # 1st start
    assert supervisor.supervise_tick(cfg) == "restarted"  # died once -> restart again
    assert supervisor.supervise_tick(cfg) == "start_throttled"  # 2nd crash -> throttle 60 s (MOD-110)
    assert supervisor.supervise_tick(cfg) == "start_throttled"  # inside the wait window: no new attempt
    assert starts["n"] == 2  # no restart endlosschleife
    supervisor._reset_throttle()
    supervisor._last_start_ok_at = None


def test_supervise_tick_throttles_after_two_same_start_errors(monkeypatch):
    from daemon import supervisor

    supervisor._reset_throttle()
    supervisor._last_start_ok_at = None
    monkeypatch.setattr(supervisor, "spotify_running", lambda *a, **k: False)
    starts = {"n": 0}

    def fake_start(path, uri=None):
        starts["n"] += 1
        supervisor.last_start_error = "start_failed"
        return False

    monkeypatch.setattr(supervisor, "start_client", fake_start)
    cfg = FakeConfig()
    assert supervisor.supervise_tick(cfg) == "start_failed"
    assert supervisor.supervise_tick(cfg) == "start_throttled"  # same error twice -> throttle (MOD-110)
    assert supervisor.supervise_tick(cfg) == "start_throttled"
    assert starts["n"] == 2
    supervisor._reset_throttle()
    supervisor._last_start_ok_at = None
    supervisor.last_start_error = None


def test_loginctl_no_active_session(monkeypatch):
    from daemon import session

    monkeypatch.setattr(session, "_loginctl", lambda *a: "ActiveSession=\n")
    assert session.active_graphical_session() is None
    assert session.active_graphical_session_env() is None


def test_start_client_uses_active_session_env(monkeypatch):
    from daemon import session, supervisor

    monkeypatch.setattr(session.sys, "platform", "linux")  # force the Linux branch on any CI runner
    monkeypatch.setattr(session, "active_graphical_session_env", lambda: {"DISPLAY": ":0", "XAUTHORITY": "/run/user/1000/Xauthority", "XDG_RUNTIME_DIR": "/run/user/1000"})
    monkeypatch.setattr(session, "active_session_uid", lambda: None)  # MOD-110: no real loginctl in this test
    popped = []

    class FakePopen:
        def __init__(self, args, **kw):
            popped.append((args, kw))

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    assert supervisor.start_client("/usr/bin/spotify", "spotify:playlist:abc") is True
    assert popped[0][0] == ["/usr/bin/spotify", "spotify:playlist:abc"]
    assert popped[0][1]["env"]["DISPLAY"] == ":0"  # MOD-050: session env passed to the child


def test_start_client_without_session_makes_no_popen(monkeypatch):
    from daemon import session, supervisor

    monkeypatch.setattr(session.sys, "platform", "linux")
    monkeypatch.setattr(session, "active_graphical_session_env", lambda: None)

    class BoomPopen:
        def __init__(self, *a, **kw):
            raise AssertionError("Popen must not be called without an active session")

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", BoomPopen)
    assert supervisor.start_client("/usr/bin/spotify") is False
    assert supervisor.last_start_error == "no_active_session"  # MOD-050


def test_listener_client_start_returns_no_active_session(listener_client, monkeypatch):
    from daemon import session, supervisor

    monkeypatch.setattr(session.sys, "platform", "linux")
    monkeypatch.setattr(session, "active_graphical_session_env", lambda: None)

    class BoomPopen:
        def __init__(self, *a, **kw):
            raise AssertionError("no Popen without active session")

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", BoomPopen)
    client, config = listener_client
    r = client.post("/command", json={"command": "client_start", "args": {}}, headers={"X-Device-Token": config.device_token})
    body = r.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "no_active_session"  # MOD-050
    assert supervisor.last_start_error == "no_active_session"


def test_start_gui_windows_branch_without_session(monkeypatch):
    from daemon import session

    monkeypatch.setattr(session.sys, "platform", "win32")
    monkeypatch.setattr(session, "active_session_id", lambda: None)
    assert session.start_gui_in_active_session(["spotify.exe"]) == "no_active_session"  # MOD-050 Windows
    monkeypatch.setattr(session, "active_session_id", lambda: 1)
    started = []
    monkeypatch.setattr(session, "start_in_active_session_windows", lambda args: started.append(args) or True)
    assert session.start_gui_in_active_session(["spotify.exe"]) is None
    assert started == [["spotify.exe"]]


# --- MOD-100: CLI a{sv} Metadata parser (fixtures from real tool output) ---

BUSCTL_METADATA = """a{sv} {
        "mpris:length"          x 212172000;
        "mpris:trackid"         o "/org/spotify/track/abc123";
        "xesam:album"           s "Testalbum";
        "xesam:artist"          as 2 "Kuenstler A" "Kuenstler B";
        "xesam:title"           s "Testlied";
        "xesam:url"             s "https://open.spotify.com/track/abc123";
}
"""

GDBUS_METADATA = "({'mpris:length': <int64 212172000>, 'mpris:trackid': <objectpath '/org/spotify/track/abc123'>, 'xesam:album': <'Testalbum'>, 'xesam:artist': <['Kuenstler A', 'Kuenstler B']>, 'xesam:title': <'Testlied'>, 'xesam:url': <'https://open.spotify.com/track/abc123'>},)\n"

DBUS_SEND_METADATA = """   variant       array [
      variant          dict entry (
            variant             string "mpris:length"
            variant             variant int64 212172000
      )
      variant          dict entry (
            variant             string "mpris:trackid"
            variant             variant objectpath "/org/spotify/track/abc123"
      )
      variant          dict entry (
            variant             string "xesam:album"
            variant             variant string "Testalbum"
      )
      variant          dict entry (
            variant             string "xesam:artist"
            variant             variant array [
                  variant                   string "Kuenstler A"
                  variant                   string "Kuenstler B"
            ]
      )
      variant          dict entry (
            variant             string "xesam:title"
            variant             variant string "Testlied"
      )
]
"""


def test_cli_metadata_busctl_fixture(monkeypatch):
    from daemon.control import linux as control

    meta = control._parse_cli_metadata(BUSCTL_METADATA, "busctl")
    assert meta["xesam:title"] == "Testlied"
    assert meta["xesam:artist"] == ["Kuenstler A", "Kuenstler B"]
    assert meta["xesam:album"] == "Testalbum"
    assert meta["mpris:length"] == 212172000
    assert meta["mpris:trackid"] == "/org/spotify/track/abc123"


def test_cli_metadata_gdbus_fixture(monkeypatch):
    from daemon.control import linux as control

    meta = control._parse_cli_metadata(GDBUS_METADATA, "gdbus")
    assert meta["xesam:title"] == "Testlied"
    assert meta["xesam:artist"] == ["Kuenstler A", "Kuenstler B"]
    assert meta["xesam:album"] == "Testalbum"
    assert meta["mpris:length"] == 212172000
    assert meta["mpris:trackid"] == "/org/spotify/track/abc123"


def test_cli_metadata_dbus_send_fixture(monkeypatch):
    from daemon.control import linux as control

    meta = control._parse_cli_metadata(DBUS_SEND_METADATA, "dbus-send")
    assert meta["xesam:title"] == "Testlied"
    assert meta["xesam:artist"] == ["Kuenstler A", "Kuenstler B"]
    assert meta["xesam:album"] == "Testalbum"
    assert meta["mpris:length"] == 212172000
    assert meta["mpris:trackid"] == "/org/spotify/track/abc123"


def test_cli_metadata_unparseable_fields_become_none():
    from daemon.control import linux as control

    meta = control._parse_cli_metadata('a{sv} { "xesam:title" s "Nur Titel"; }', "busctl")
    assert meta is not None
    assert meta["xesam:title"] == "Nur Titel"
    assert meta["xesam:artist"] is None and meta["mpris:length"] is None  # no exception, per-field None
    assert control._parse_cli_metadata("garbage, no dict at all", "busctl") is None
    assert control._parse_cli_metadata("", "gdbus") is None


def test_get_state_via_cli_metadata_full_playback(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    monkeypatch.setattr(control.shutil, "which", lambda tool: f"/usr/bin/{tool}" if tool == "busctl" else None)

    def fake_run(cmd, *a, **kw):
        prop = cmd[-1]
        if prop == "PlaybackStatus":
            return FakeProc(0, '   s "Playing"\n')
        if prop == "Metadata":
            return FakeProc(0, BUSCTL_METADATA)
        if prop == "Position":
            return FakeProc(0, "   x 42424000\n")
        raise AssertionError(prop)

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    state = control.get_state()  # dbus_backend=cli path end to end
    assert state["playing"] is True
    assert state["title"] == "Testlied"
    assert state["artist"] == "Kuenstler A"
    assert state["position_ms"] == 42424


def test_get_state_cli_metadata_unparseable_no_str_get_exception(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    monkeypatch.setattr(control.shutil, "which", lambda tool: f"/usr/bin/{tool}" if tool in ("busctl", "gdbus", "dbus-send") else None)
    _patch_run(monkeypatch, {"busctl": FakeProc(0, "unparseable"), "gdbus": FakeProc(0, "no dict"), "dbus-send": FakeProc(0, "")})
    # PlaybackStatus parses, Metadata does not -> get_state must not raise
    # "'str' object has no attribute 'get'" but return the safe fallback
    state = control.get_state()
    assert state["playing"] is False
    assert state["title"] is None and state["artist"] is None
    assert state["error"] == "unavailable"


def test_cli_metadata_stage_fallback_busctl_fails_gdbus_works(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    monkeypatch.setattr(control.shutil, "which", lambda tool: f"/usr/bin/{tool}" if tool in ("busctl", "gdbus") else None)
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append(cmd[0])
        return FakeProc(1, "service unknown") if cmd[0] == "busctl" else FakeProc(0, GDBUS_METADATA)

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    meta = control._mpris_call("org.mpris.MediaPlayer2.Player.Metadata")
    assert calls == ["busctl", "gdbus"]  # busctl exit code != 0 -> next stage (MOD-100)
    assert meta["xesam:title"] == "Testlied"


# --- MOD-120: OS volume via pactl with the session env, robust sink-input match ---

PIPEWIRE_SINK_INPUTS_FULL = """Sink Input #77
	Driver: pipewire-pulse
	Owner Module: n/a
	Client: 91
	Sink: 44
	Sample Specification: float32le 2ch 48000Hz
	Channel Map: front-left,front-right
	Format: pcm, format.sample_format = "float32le" format.channels = "2"
	Corked: no
	Mute: no
	Volume: front-left: 65536 / 100% / 0,00 dB,   front-right: 65536 / 100% / 0,00 dB
	balance 0,00
	Buffer Latency: 0 usec
	Sink Latency: 0 usec
	Resample method: n/a
	Properties:
		media.name = "Playback"
		application.name = "Spotify"
		application.process.id = "8801"
		application.process.user = "alice"
		application.process.binary = "spotify"
		application.language = "en_US.UTF-8"
		window.x11.display = ":1"
Sink Input #80
	Driver: pipewire-pulse
	Properties:
		media.name = "Playback"
		application.name = "Vivaldi"
		application.process.binary = "vivaldi-bin"
"""

PULSEAUDIO_SINK_INPUTS_FULL = """Sink Input #55
	Driver: protocol-native.c
	Owner Module: 11
	Client: 12
	Sink: 1
	Sample Specification: s16le 2ch 44100Hz
	Corked: no
	Mute: no
	Volume: front-left: 65536 / 100% / 0,00 dB
	Properties:
		media.name = "Spotify"
		application.process.binary = ""
		application.name = "Spotify"
		application.process.id = "4242"
Sink Input #60
	Driver: protocol-native.c
	Properties:
		application.process.binary = "firefox"
		application.name = "Firefox"
"""

SESSION_ENV = {"XDG_RUNTIME_DIR": "/run/user/1000", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus", "DISPLAY": ":1"}


class _VolumeRunner:
    """Fake subprocess for pactl: records env per call, serves fixtures per args."""

    def __init__(self, full_output, short_output="", info_fails=False):
        self.full_output = full_output
        self.short_output = short_output
        self.info_fails = info_fails
        self.calls = []

    def check_output(self, cmd, *a, **kw):
        self.calls.append((cmd, kw.get("env")))
        if cmd[1] == "info" and self.info_fails:
            raise subprocess.CalledProcessError(1, cmd)
        if cmd[1:4] == ["list", "sink-inputs", "short"]:
            return self.short_output
        if cmd[1:] == ["list", "sink-inputs"]:
            return self.full_output
        return "Server: PipeWire\n"

    def check_call(self, cmd, *a, **kw):
        self.calls.append((cmd, kw.get("env")))
        return 0


def _patch_pactl(monkeypatch, runner):
    from daemon.control import linux as control

    monkeypatch.setattr(control.subprocess, "check_output", runner.check_output)
    monkeypatch.setattr(control.subprocess, "check_call", runner.check_call)
    monkeypatch.setattr(control, "_session_env", lambda: dict(SESSION_ENV))


def test_set_volume_pipewire_full_output_sets_sink_input_volume(monkeypatch):
    from daemon.control import linux as control

    runner = _VolumeRunner(PIPEWIRE_SINK_INPUTS_FULL, "77\t44\tpipewire-pulse\tfloat32le 2ch 48000Hz\tspotify\n")
    _patch_pactl(monkeypatch, runner)
    result = control.set_volume(42)
    assert result["ok"] is True
    set_calls = [c for c in runner.calls if c[0][1] == "set-sink-input-volume"]
    assert set_calls == [(["pactl", "set-sink-input-volume", "77", "42%"], SESSION_ENV)]  # MOD-120
    assert all(env == SESSION_ENV for _, env in runner.calls)  # every pactl call uses the session env


def test_set_volume_pulseaudio_matches_application_name(monkeypatch):
    from daemon.control import linux as control

    runner = _VolumeRunner(PULSEAUDIO_SINK_INPUTS_FULL)
    _patch_pactl(monkeypatch, runner)
    result = control.set_volume(80)
    assert result["ok"] is True  # matched via application.name = "Spotify" (binary empty)
    set_calls = [c for c in runner.calls if c[0][1] == "set-sink-input-volume"]
    assert set_calls[0][0][2] == "55"


def test_set_volume_no_sink_input_returns_code(monkeypatch):
    from daemon.control import linux as control

    runner = _VolumeRunner("Sink Input #80\n\tProperties:\n\t\tapplication.process.binary = \"vivaldi-bin\"\n\t\tapplication.name = \"Vivaldi\"\n", "80\t44\tpipewire-pulse\tfloat32le\tvivaldi-bin\n")
    _patch_pactl(monkeypatch, runner)
    result = control.set_volume(50)
    assert result["ok"] is False
    assert result["error"]["code"] == "no_sink_input"  # MOD-120


def test_set_volume_no_audio_server_returns_code(monkeypatch):
    from daemon.control import linux as control

    runner = _VolumeRunner("", info_fails=True)
    _patch_pactl(monkeypatch, runner)
    result = control.set_volume(50)
    assert result["ok"] is False
    assert result["error"]["code"] == "no_audio_server"  # MOD-120


def test_set_volume_short_output_supplementary_hint(monkeypatch):
    from daemon.control import linux as control

    # full output without a spotify match, but the short 5th column says spotify
    runner = _VolumeRunner("Sink Input #9\n\tProperties:\n\t\tapplication.process.binary = \"cef\"\n", "9\t1\tprotocol-native.c\ts16le 2ch 44100Hz\tspotify\n")
    _patch_pactl(monkeypatch, runner)
    result = control.set_volume(10)
    assert result["ok"] is True
    assert runner.calls[-1][0][2] == "9"  # MOD-120: short output used as Zusatzinformation


def test_listener_volume_returns_error_code_to_admin_ui(listener_client):
    from daemon import listener

    class VolumeFailControl(FakeControl):
        def set_volume(self, percent):
            return {"ok": False, "error": {"code": "no_sink_input", "message": "Kein Spotify-Sink-Input gefunden"}}

    client, config = listener_client
    app = create_listener(config, VolumeFailControl(), FakeDevices())
    c = TestClient(app)
    r = c.post("/command", json={"command": "volume", "args": {"percent": 30}}, headers={"X-Device-Token": config.device_token})
    body = r.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "no_sink_input"  # MOD-120: Admin-UI shows the cause


# --- MOD-130: daemon log ring buffer + heartbeat log transport (delta/ack) ---


def test_log_ring_buffer_seq_delta_ack_and_secret_redaction():
    import logging as _logging

    from daemon.logbuffer import LogRingBuffer

    buf = LogRingBuffer(capacity=5, secrets=("super-secret-token",))
    buf.setFormatter(_logging.Formatter("%(message)s"))
    log = _logging.getLogger("test.mod130.ring")
    log.addHandler(buf)
    log.setLevel(_logging.INFO)
    log.propagate = False
    try:
        log.info("hello")
        log.warning("token is super-secret-token here")
        log.error("boom")
        entries = buf.entries_since(0, limit=100)
        assert [e["seq"] for e in entries] == [1, 2, 3]
        assert all(e["boot_id"] == buf.boot_id for e in entries)  # boot_id = daemon start
        assert "super-secret-token" not in entries[1]["message"] and "***" in entries[1]["message"]  # never transported
        assert buf.entries_since(2, limit=100) == [entries[2]]  # delta since ack
        buf.ack(2)
        assert [e["seq"] for e in buf.entries_since(0)] == [3]  # confirmed entries deleted
        for i in range(10):
            log.info("x%d", i)
        assert len(buf.entries_since(0, limit=1000)) == 5  # capacity enforced
    finally:
        log.removeHandler(buf)


async def test_heartbeat_loop_sends_log_delta_and_applies_ack():
    import logging as _logging

    from daemon.heartbeat import heartbeat_loop
    from daemon.logbuffer import LogRingBuffer

    buf = LogRingBuffer(secrets=("test-token",))
    buf.setFormatter(_logging.Formatter("%(message)s"))
    log = _logging.getLogger("test.mod130.hb")
    log.addHandler(buf)
    log.setLevel(_logging.INFO)
    log.propagate = False
    log.info("first")
    log.info("second")
    try:
        clock = FakeClock()
        cfg = FakeConfig()
        cfg.heartbeat_interval_sec = 1.0
        sends = []
        acks = iter([2, 2, 2, 2, 2])

        async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, log_entries=None, **kwargs):
            sends.append({"t": clock.t, "log": log_entries})
            return {"ok": True, "log_ack": next(acks)}

        task = asyncio.ensure_future(
            heartbeat_loop(cfg, ScriptedControl(clock), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, log_buffer=buf)
        )
        try:
            for _ in range(10000):
                if len(sends) >= 3:
                    break
                await asyncio.sleep(0)
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        assert [e["seq"] for e in sends[0]["log"]] == [1, 2]  # all entries since ack 0, max 100/beat
        assert sends[1]["log"] == []  # acked -> empty delta on the next beat
        assert buf.entries_since(0) == []  # confirmed entries deleted in the daemon
    finally:
        log.removeHandler(buf)


# --- MOD-220: child process stdout/stderr are piped into the daemon log ring buffer ---


class _FakeStream:
    def __init__(self, lines):
        self._lines = list(lines)
        self.closed = False

    def readline(self):
        if self._lines:
            line = self._lines.pop(0)
            return line if line.endswith("\n") else line + "\n"
        return ""

    def close(self):
        self.closed = True


class _FakeChildProc:
    def __init__(self, stdout_lines=(), stderr_lines=()):
        self.stdout = _FakeStream(stdout_lines)
        self.stderr = _FakeStream(stderr_lines)


def test_mod220_child_stderr_lands_in_ring_buffer_as_warning():
    import logging as _logging

    from daemon import session
    from daemon.logbuffer import LogRingBuffer

    buf = LogRingBuffer(secrets=("test-token",))
    buf.setFormatter(_logging.Formatter("%(message)s"))
    root = _logging.getLogger()
    root.addHandler(buf)
    old_level = root.level
    root.setLevel(_logging.INFO)
    try:
        proc = _FakeChildProc(
            stdout_lines=["spotify started"],
            stderr_lines=["Authorization required, but no authorization protocol specified", "device token test-token leaked"],
        )
        threads = session.spawn_output_pumps(proc, "spotify")
        for t in threads:
            t.join(timeout=5)
        entries = buf.entries_since(0)
        by_level = {}
        for e in entries:
            by_level.setdefault(e["level"], []).append(e)
        assert any("Authorization required, but no authorization protocol specified" in e["message"] for e in by_level.get("WARNING", [])), entries
        assert all(e["logger"] == session.CHILD_LOGGER_NAME for e in entries)
        assert all(e["message"].startswith("spotify: ") for e in entries)  # child process name in the message
        assert any("spotify started" in e["message"] for e in by_level.get("INFO", []))
        # secret redaction applies to child output too
        assert all("test-token" not in e["message"] for e in entries)
        assert any("***" in e["message"] for e in by_level.get("WARNING", []))
    finally:
        root.removeHandler(buf)
        root.setLevel(old_level)


def test_mod220_no_child_output_no_entries():
    import logging as _logging

    from daemon import session
    from daemon.logbuffer import LogRingBuffer

    buf = LogRingBuffer()
    buf.setFormatter(_logging.Formatter("%(message)s"))
    root = _logging.getLogger()
    root.addHandler(buf)
    old_level = root.level
    root.setLevel(_logging.INFO)
    try:
        proc = _FakeChildProc()  # silent child
        threads = session.spawn_output_pumps(proc, "spotify")
        for t in threads:
            t.join(timeout=5)
        assert buf.entries_since(0) == []
    finally:
        root.removeHandler(buf)
        root.setLevel(old_level)


def test_mod220_start_gui_pipes_child_output(monkeypatch):
    from daemon import session, supervisor

    monkeypatch.setattr(session.sys, "platform", "linux")
    monkeypatch.setattr(
        session, "active_graphical_session_env",
        lambda: {"DISPLAY": ":1", "XAUTHORITY": "/run/user/1000/Xauthority", "XDG_RUNTIME_DIR": "/run/user/1000"},
    )
    monkeypatch.setattr(session, "active_session_uid", lambda: 1000)
    popped = []

    def fake_popen(args, **kw):
        popped.append((args, kw))
        return _FakeChildProc(stderr_lines=["Authorization required, but no authorization protocol specified"])

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    import logging as _logging
    from daemon.logbuffer import LogRingBuffer

    buf = LogRingBuffer()
    buf.setFormatter(_logging.Formatter("%(message)s"))
    root = _logging.getLogger()
    root.addHandler(buf)
    old_level = root.level
    root.setLevel(_logging.INFO)
    try:
        assert supervisor.start_client("/usr/bin/spotify") is True
        args, kw = popped[0]
        assert kw["stdout"] is subprocess.PIPE and kw["stderr"] is subprocess.PIPE  # MOD-220: pipes
        for _ in range(100):
            entries = buf.entries_since(0)
            if any("Authorization required" in e["message"] for e in entries):
                break
            time.sleep(0.05)
        entries = buf.entries_since(0)
        assert any(e["level"] == "WARNING" and "Authorization required, but no authorization protocol specified" in e["message"] and e["message"].startswith("spotify: ") for e in entries), entries
    finally:
        root.removeHandler(buf)
        root.setLevel(old_level)


# --- MOD-230: documented XAUTHORITY detection chain (leader env -> XWayland/compositor env -> convention paths) ---


def _mod230_session():
    return {"Id": "42", "Type": "wayland", "Display": ":1", "RuntimePath": "/run/user/1000", "UID": "1000", "Leader": "1234"}


def test_mod230_chain_stage1_leader_env(monkeypatch):
    from daemon import session

    sess = _mod230_session()
    path, stage = session.resolve_xauthority(sess, {"XAUTHORITY": "/run/user/1000/.mutter-Xwaylandauth.ABC123"}, 1000)
    assert path == "/run/user/1000/.mutter-Xwaylandauth.ABC123" and stage == "leader-env"


def test_mod230_chain_stage2_xwayland_compositor_env(monkeypatch):
    from daemon import session

    # stage 1 empty; stage 2 finds the XWayland process via psutil + /proc/<pid>/environ
    monkeypatch.setattr(session, "_read_proc_environ", lambda pid: {"XAUTHORITY": "/run/user/1000/.mutter-Xwaylandauth.XYZ"} if pid == 555 else {})

    class FakeProc:
        def __init__(self, name, pid, uid):
            self.info = {"name": name, "pid": pid}
            self._uid = uid

        def uids(self):
            class U:
                real = self._uid
            return U()

    import psutil

    monkeypatch.setattr(psutil, "process_iter", lambda attrs: [FakeProc("Xwayland", 555, 1000), FakeProc("bash", 1234, 1000)])
    sess = _mod230_session()
    path, stage = session.resolve_xauthority(sess, {}, 1000)
    assert path == "/run/user/1000/.mutter-Xwaylandauth.XYZ" and stage == "xwayland-compositor-env"
    # another user's XWayland is ignored
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: [FakeProc("Xwayland", 555, 0)])
    path, stage = session.resolve_xauthority(sess, {}, 1000)
    assert (path, stage) == (None, "none") or stage.startswith("convention-path")


def test_mod230_chain_stage3_convention_paths(monkeypatch):
    from daemon import session

    monkeypatch.setattr(session, "_xwayland_compositor_env_xauthority", lambda uid: None)
    gdm = session.os.path.join("/run/user/1000", "gdm", "Xauthority")
    monkeypatch.setattr(session.os.path, "exists", lambda p: p == gdm)
    monkeypatch.setattr(session.os, "access", lambda p, mode: p == gdm)
    sess = _mod230_session()
    path, stage = session.resolve_xauthority(sess, {}, 1000)
    assert path == gdm and stage == f"convention-path:{gdm}"


def test_mod230_chain_no_hit_returns_none(monkeypatch):
    from daemon import session

    monkeypatch.setattr(session, "_xwayland_compositor_env_xauthority", lambda uid: None)
    monkeypatch.setattr(session.os.path, "exists", lambda p: False)
    monkeypatch.setattr(session.os, "access", lambda p, mode: False)
    sess = _mod230_session()
    monkeypatch.setattr(session, "_session_user_home", lambda uid: "/home/user")
    path, stage = session.resolve_xauthority(sess, {}, 1000)
    assert path is None and stage == "none"


def test_mod230_no_xauthority_means_defined_error_no_start(monkeypatch, caplog):
    from daemon import session

    monkeypatch.setattr(session.sys, "platform", "linux")
    monkeypatch.setattr(session, "active_graphical_session_env", lambda: {"DISPLAY": ":1", "XDG_RUNTIME_DIR": "/run/user/1000"})  # no XAUTHORITY
    monkeypatch.setattr(session, "active_session_uid", lambda: 1000)

    class BoomPopen:
        def __init__(self, *a, **kw):
            raise AssertionError("Popen must not be called without a resolved XAUTHORITY")

    monkeypatch.setattr(subprocess, "Popen", BoomPopen)
    with caplog.at_level("ERROR", logger="daemon.session"):
        err = session.start_gui_in_active_session(["/usr/bin/spotify"])
    assert err == "no_xauthority"  # MOD-230: defined error with diagnosis instead of a start
    assert any("no XAUTHORITY resolved" in r.message for r in caplog.records)


def test_mod230_launch_env_logged_without_secrets(monkeypatch, caplog):
    from daemon import session

    env = {
        "DISPLAY": ":1", "WAYLAND_DISPLAY": "wayland-1", "XAUTHORITY": "/run/user/1000/Xauthority",
        "XDG_RUNTIME_DIR": "/run/user/1000", "HOME": "/home/user",
        "DEVICE_TOKEN": "super-secret-token-value", "PATH": "/usr/bin",
    }
    with caplog.at_level("INFO", logger="daemon.session"):
        session._log_launch_env(["/usr/bin/spotify"], env, 1000)
    text = "\n".join(r.message for r in caplog.records)
    assert "super-secret-token-value" not in text  # secret value never logged
    assert "DEVICE_TOKEN" in text  # key names are logged in full
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "HOME"):
        assert env[key] in text  # safe values logged


def test_mod230_env_uses_stage2_xauthority(monkeypatch):
    from daemon import session

    monkeypatch.setattr(session, "_loginctl", lambda *a: _loginctl_outputs()[a])
    monkeypatch.setattr(session, "_read_proc_environ", lambda pid: {})  # leader env empty
    monkeypatch.setattr(session, "_xwayland_compositor_env_xauthority", lambda uid: "/run/user/1000/.mutter-Xwaylandauth.QQQ")
    env = session.active_graphical_session_env()
    assert env["XAUTHORITY"] == "/run/user/1000/.mutter-Xwaylandauth.QQQ"  # MOD-230 stage 2 hit


# --- MOD-240: installer creates the venv with --system-site-packages; binding beats CLI ---


def test_mod240_install_sh_venv_uses_system_site_packages():
    from pathlib import Path

    sh = (Path(__file__).resolve().parents[1] / "install.sh").read_text(encoding="utf-8")
    # all three venv creation branches (root /opt, sudo -u desktop user, plain user)
    assert sh.count("python3 -m venv --system-site-packages") == 3
    assert 'python3 -m venv "$VENV_DIR"' not in sh  # no plain venv creation left


def test_mod240_detect_dbus_backend_importable_binding_beats_cli(monkeypatch):
    from daemon.control import linux as control

    # system-site-packages venv: system dbus binding importable although CLI tools exist too
    monkeypatch.setattr(control, "_HAS_PYDBUS", False)
    monkeypatch.setattr(control, "_HAS_DBUS", True)
    monkeypatch.setattr(control.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    assert control.detect_dbus_backend() == "dbus-python"  # binding has priority over cli
    monkeypatch.setattr(control, "_HAS_PYDBUS", True)
    monkeypatch.setattr(control, "_HAS_DBUS", False)
    assert control.detect_dbus_backend() == "pydbus"


# --- MOD-350: read-only get_volume / get_device_volume commands ---


class FakeReadOnlyControl(FakeControl):
    def get_volume(self):
        return {"ok": True, "percent": 42}

    def get_device_volume(self):
        return {"ok": True, "percent": 77}


def test_get_volume_command_returns_state_percent():
    config = FakeConfig()
    app = create_listener(config, FakeReadOnlyControl(), FakeDevices())
    c = TestClient(app)
    r = c.post("/command", json={"command": "get_volume", "args": {}}, headers={"X-Device-Token": config.device_token})
    assert r.json() == {"ok": True, "state": {"percent": 42}}  # read-only, normalized


def test_get_device_volume_command_returns_state_percent():
    config = FakeConfig()
    app = create_listener(config, FakeReadOnlyControl(), FakeDevices())
    c = TestClient(app)
    r = c.post("/command", json={"command": "get_device_volume", "args": {}}, headers={"X-Device-Token": config.device_token})
    assert r.json() == {"ok": True, "state": {"percent": 77}}


def test_get_volume_error_passthrough():
    class ErrControl(FakeControl):
        def get_volume(self):
            return {"ok": False, "error": {"code": "no_sink_input", "message": "Kein Spotify-Sink-Input gefunden"}}

    config = FakeConfig()
    app = create_listener(config, ErrControl(), FakeDevices())
    c = TestClient(app)
    r = c.post("/command", json={"command": "get_volume", "args": {}}, headers={"X-Device-Token": config.device_token})
    body = r.json()
    assert body["ok"] is False and body["error"]["code"] == "no_sink_input"


def test_set_device_response_includes_refreshed_devices():
    # MOD-352: set_device must return the refreshed device list so the backend can
    # update the "(Standard)" marker without a second list_devices round trip
    config = FakeConfig()
    devices = FakeDevices()
    app = create_listener(config, FakeControl(), devices)
    c = TestClient(app)
    r = c.post("/command", json={"command": "set_device", "args": {"device_id": "sink1"}}, headers={"X-Device-Token": config.device_token})
    body = r.json()
    assert body["ok"] is True
    assert body["state"]["devices"] == [{"id": "sink1", "name": "Speaker", "is_default": True}]


def test_linux_get_volume_parses_spotify_sink_input_percent(monkeypatch):
    from daemon.control import linux as control

    sink_inputs = """Sink Input #55
\tDriver: PipeWire
\tVolume: front-left: 65536 /  64% / 0,00 dB,   front-right: 65536 /  64% / 0,00 dB
\tProperties:
\t\tapplication.process.binary = "spotify"
\t\tapplication.name = "Spotify"
Sink Input #12
\tDriver: PipeWire
\tVolume: front-left: 30000 /  46% / -14,00 dB,   front-right: 30000 /  46% / -14,00 dB
\tProperties:
\t\tapplication.process.binary = "firefox"
"""

    def fake_check_output(cmd, *a, **kw):
        if cmd[1] == "info":
            return "Server String: PipeWire"
        if cmd[1:3] == ["list", "sink-inputs"]:
            return sink_inputs
        raise AssertionError(f"unexpected pactl call: {cmd}")

    monkeypatch.setattr(control.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(control, "_session_env", lambda: None)
    result = control.get_volume()
    assert result == {"ok": True, "percent": 64}  # spotify sink-input, not firefox


def test_linux_get_volume_no_sink_input(monkeypatch):
    from daemon.control import linux as control

    def fake_check_output(cmd, *a, **kw):
        if cmd[1] == "info":
            return "ok"
        return "Sink Input #1\n\tVolume: front-left: 1 /   5% / x dB\n\tProperties:\n\t\tapplication.process.binary = \"firefox\"\n"

    monkeypatch.setattr(control.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(control, "_session_env", lambda: None)
    result = control.get_volume()
    assert result["ok"] is False and result["error"]["code"] == "no_sink_input"


def test_linux_get_device_volume_reads_default_sink(monkeypatch):
    from daemon.control import linux as control

    calls = []

    def fake_check_output(cmd, *a, **kw):
        calls.append(cmd)
        if cmd[1] == "info":
            return "ok"
        if cmd[1] == "get-default-sink":
            return "alsa_output.pci.analog-stereo\n"
        if cmd[1:3] == ["get-sink-volume", "alsa_output.pci.analog-stereo"]:
            return "Volume: front-left: 40000 /  61% / -12,00 dB,   front-right: 40000 /  61% / -12,00 dB\n"
        raise AssertionError(f"unexpected pactl call: {cmd}")

    monkeypatch.setattr(control.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(control, "_session_env", lambda: None)
    assert control.get_device_volume() == {"ok": True, "percent": 61}
    assert not any(cmd[1] == "set-sink-volume" for cmd in calls)  # read-only: never sets


def test_linux_get_state_includes_duration_ms_from_mpris_length(monkeypatch):
    from daemon.control import linux as control

    control._position_stage_logged.clear()
    monkeypatch.setattr(
        control,
        "_mpris_call",
        lambda method: "Playing" if method.endswith("PlaybackStatus") else {"xesam:title": "Song", "xesam:artist": ["A"], "mpris:length": 200000000},
    )
    _patch_run(monkeypatch, {"busctl": FakeProc(0, "x 5000000")})
    state = control.get_state()
    assert state["duration_ms"] == 200000  # MOD-353: mpris:length microseconds -> ms


# --- MOD-360: robust client detection (name / exe / cmdline basename) ---


class FakeProcInfo:
    def __init__(self, info):
        self.info = info


def _patch_process_iter(monkeypatch, procs):
    monkeypatch.setattr(supervisor.psutil, "process_iter", lambda attrs=None: [FakeProcInfo(p) for p in procs])


def test_spotify_running_matches_process_name(monkeypatch):
    _patch_process_iter(monkeypatch, [{"name": "Spotify", "exe": None, "cmdline": None}])
    assert supervisor.spotify_running() is True


def test_spotify_running_matches_exe_basename_of_configured_path(monkeypatch):
    # e.g. wrapper installs: configured /usr/bin/spotify-launcher, real process exe differs
    _patch_process_iter(monkeypatch, [{"name": "spotify-launcher", "exe": "/usr/bin/spotify-launcher", "cmdline": ["/usr/bin/spotify-launcher"]}])
    assert supervisor.spotify_running("/usr/bin/spotify-launcher") is True
    _patch_process_iter(monkeypatch, [{"name": "wrapper", "exe": None, "cmdline": ["/opt/spotify/spotify", "--flag"]}])
    assert supervisor.spotify_running("/opt/spotify/spotify") is True  # cmdline basename matches too


def test_spotify_running_matches_cmdline_basename_and_windows_exe(monkeypatch):
    _patch_process_iter(monkeypatch, [{"name": "app", "exe": r"C:\Apps\Spotify\Spotify.exe", "cmdline": [r"C:\Apps\Spotify\Spotify.exe"]}])
    assert supervisor.spotify_running() is True  # spotify.exe in default names
    _patch_process_iter(monkeypatch, [{"name": "wrapper", "exe": None, "cmdline": ["/snap/bin/spotify", "--foo"]}])
    assert supervisor.spotify_running("/snap/bin/spotify") is True


def _patch_ps(monkeypatch, stdout="", returncode=0):
    """MOD-372: fake `ps -ax -o pid=,comm=,args=` output (pid comm args0 per row)."""

    class FakePsProc:
        def __init__(self):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = ""

    monkeypatch.setattr(supervisor.subprocess, "run", lambda *a, **kw: FakePsProc())


def test_spotify_running_false_logs_throttled_diagnostic(monkeypatch, caplog):
    supervisor._last_diag_log_at = -9999.0  # force the diagnostic line
    _patch_process_iter(monkeypatch, [{"name": "bash", "exe": "/usr/bin/bash", "cmdline": ["/usr/bin/bash"]}])
    _patch_ps(monkeypatch, stdout="   100 bash /usr/bin/bash\n")  # MOD-372: ps fallback finds nothing either
    with caplog.at_level("WARNING", logger="daemon.supervisor"):
        assert supervisor.spotify_running("/usr/bin/spotify") is False
    # MOD-373: bounded diagnostic - candidates and process count, but never a process list
    assert any("not recognized" in r.message and "spotify" in r.message and "total=" in r.message for r in caplog.records)
    assert not any("not recognized" in r.message and "bash" in r.message for r in caplog.records)
    caplog.clear()
    with caplog.at_level("WARNING", logger="daemon.supervisor"):
        assert supervisor.spotify_running("/usr/bin/spotify") is False
    assert not any("not recognized" in r.message for r in caplog.records)  # throttled


def test_supervise_tick_passes_configured_exe_path(monkeypatch):
    seen = {}

    def fake_running(executable_path=None):
        seen["path"] = executable_path
        return True

    monkeypatch.setattr(supervisor, "spotify_running", fake_running)
    cfg = FakeConfig()
    assert supervisor.supervise_tick(cfg) == "running"
    assert seen["path"] == "/usr/bin/spotify"


# --- MOD-372: ps fallback stage for client detection ---


def test_spotify_running_detects_opt_spotify_via_ps_fallback(monkeypatch):
    # psutil sees nothing, but `ps -ax` shows the client as /opt/spotify/spotify
    _patch_process_iter(monkeypatch, [{"name": "bash", "exe": "/usr/bin/bash", "cmdline": ["/usr/bin/bash"]}])
    _patch_ps(monkeypatch, stdout="   100 bash /usr/bin/bash\n  4242 spotify /opt/spotify/spotify\n")
    assert supervisor.spotify_running("/usr/bin/spotify") is True


def test_spotify_running_ps_fallback_matches_args0_substring_case_insensitive(monkeypatch):
    _patch_process_iter(monkeypatch, [])
    _patch_ps(monkeypatch, stdout="  4242 custom /opt/Spotify/spotify --flag\n")
    assert supervisor.spotify_running() is True  # "spotify" substring in args[0]


def test_spotify_running_ps_fallback_detection_stage_logged_throttled(monkeypatch, caplog):
    supervisor._last_detect_log_at = -9999.0
    _patch_process_iter(monkeypatch, [])
    _patch_ps(monkeypatch, stdout="  4242 spotify /opt/spotify/spotify\n")
    with caplog.at_level("INFO", logger="daemon.supervisor"):
        assert supervisor.spotify_running() is True
    assert any("detected via ps" in r.message for r in caplog.records)
    caplog.clear()
    with caplog.at_level("INFO", logger="daemon.supervisor"):
        assert supervisor.spotify_running() is True
    assert not any("detected via" in r.message for r in caplog.records)  # throttled
    supervisor._last_detect_log_at = -9999.0


def test_spotify_running_false_when_both_stages_find_nothing_and_throttle_unaffected(monkeypatch):
    supervisor._reset_throttle()
    supervisor._last_start_ok_at = None
    _patch_process_iter(monkeypatch, [{"name": "bash", "exe": "/usr/bin/bash", "cmdline": ["/usr/bin/bash"]}])
    _patch_ps(monkeypatch, stdout="   100 bash /usr/bin/bash\n")
    assert supervisor.spotify_running("/usr/bin/spotify") is False
    starts = {"n": 0}
    monkeypatch.setattr(supervisor, "start_client", lambda *a, **k: starts.__setitem__("n", starts["n"] + 1) or True)
    cfg = FakeConfig()
    assert supervisor.supervise_tick(cfg) == "restarted"  # restart throttle unaffected
    assert starts["n"] == 1
    supervisor._reset_throttle()
    supervisor._last_start_ok_at = None


def test_restart_client_kills_client_detected_by_ps_fallback(monkeypatch):
    _patch_process_iter(monkeypatch, [])  # psutil-only kill loop sees nothing
    _patch_ps(monkeypatch, stdout="  4242 spotify /opt/spotify/spotify\n")
    killed = []

    class FakeKillProc:
        def __init__(self, pid):
            self.pid = pid

        def kill(self):
            killed.append(self.pid)

    monkeypatch.setattr(supervisor.psutil, "Process", FakeKillProc)
    monkeypatch.setattr(supervisor, "start_client", lambda *a, **k: True)
    assert supervisor.restart_client("/usr/bin/spotify") is True
    assert killed == [4242]  # killed via the same combined matcher, not the psutil-only loop


# --- MOD-373: the daemon log must never contain the full process list ---


def test_diagnostic_never_logs_non_spotify_process_names(monkeypatch, caplog):
    supervisor._last_diag_log_at = -9999.0  # force the diagnostic line
    names = ["bash", "vim", "kworker/u8:2", "pipewire", "Xwayland"]
    _patch_process_iter(
        monkeypatch,
        [{"name": n, "exe": f"/usr/bin/{n}", "cmdline": [f"/usr/bin/{n}"]} for n in names],
    )
    _patch_ps(monkeypatch, stdout="".join(f"  {100 + i} {n} /usr/bin/{n}\n" for i, n in enumerate(names)))
    with caplog.at_level("WARNING", logger="daemon.supervisor"):
        assert supervisor.spotify_running("/usr/bin/spotify") is False
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING and "not recognized" in r.message]
    assert len(warnings) == 1
    msg = warnings[0]
    for n in names:  # none of the non-spotify process names may appear
        assert n not in msg
    assert "spotify" in msg  # match candidates are still logged
    assert f"total={len(names)}" in msg  # process count is logged
    assert "spotify-name-hits=0" in msg
    supervisor._last_diag_log_at = -9999.0


def test_diagnostic_counts_spotify_name_hits_without_logging_names(monkeypatch, caplog):
    supervisor._last_diag_log_at = -9999.0
    _patch_process_iter(
        monkeypatch,
        [
            {"name": "bash", "exe": "/usr/bin/bash", "cmdline": ["/usr/bin/bash"]},
            {"name": "spotifyd", "exe": "/usr/bin/spotifyd", "cmdline": ["/usr/bin/spotifyd"]},  # contains "spotify", basename is no candidate
        ],
    )
    _patch_ps(monkeypatch, stdout="  100 bash /usr/bin/bash\n")
    with caplog.at_level("WARNING", logger="daemon.supervisor"):
        assert supervisor.spotify_running("/usr/bin/spotify-launcher") is False  # basename "spotifyd" is no match candidate
    msg = next(r.message for r in caplog.records if r.levelno == logging.WARNING and "not recognized" in r.message)
    assert "total=2" in msg and "spotify-name-hits=1" in msg
    assert "spotifyd" not in msg and "bash" not in msg  # count only, no names
    supervisor._last_diag_log_at = -9999.0


# --- MOD-362: heartbeat HTTP request lines must not flood the daemon log ---


def test_heartbeat_http_loggers_silenced_to_warning():
    import logging

    from daemon.main import silence_heartbeat_http_logging

    silence_heartbeat_http_logging()
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
    # warnings/errors still propagate (level allows them, root handler at INFO transports them)
    assert logging.getLogger("httpx").isEnabledFor(logging.WARNING)
    assert logging.getLogger("httpx").isEnabledFor(logging.ERROR)
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


# --- MOD-371: runtime fallback chain pydbus -> dbus-python -> CLI ---


def _reset_mpris_chain(monkeypatch, has_pydbus=True, has_dbus=True):
    from daemon.control import linux as control

    control._mpris_stage_warned.clear()
    monkeypatch.setattr(control, "_sticky_mpris_stage", None)
    monkeypatch.setattr(control, "_HAS_PYDBUS", has_pydbus)
    monkeypatch.setattr(control, "_HAS_DBUS", has_dbus)
    return control


def test_mpris_chain_pydbus_runtime_error_falls_to_dbus_python(monkeypatch):
    control = _reset_mpris_chain(monkeypatch)

    def boom_pydbus(method, *args):
        raise RuntimeError("SessionBus unavailable")

    monkeypatch.setattr(control, "_mpris_call_pydbus", boom_pydbus)
    monkeypatch.setattr(control, "_mpris_call_dbuspython", lambda method, *args: "Playing")
    assert control._mpris_call("org.mpris.MediaPlayer2.Player.PlaybackStatus") == "Playing"
    assert control._sticky_mpris_stage == "dbus-python"  # last working stage is sticky


def test_mpris_chain_both_modules_fail_falls_to_cli(monkeypatch):
    control = _reset_mpris_chain(monkeypatch)

    def boom(method, *args):
        raise RuntimeError("no bus")

    monkeypatch.setattr(control, "_mpris_call_pydbus", boom)
    monkeypatch.setattr(control, "_mpris_call_dbuspython", boom)
    monkeypatch.setattr(control, "_mpris_call_cli", lambda method, *args: True)
    assert control._mpris_call("Play") is True
    assert control._sticky_mpris_stage == "cli"


def test_mpris_chain_all_stages_fail_fallback_and_one_warning_per_stage(monkeypatch, caplog):
    control = _reset_mpris_chain(monkeypatch)

    def boom(method, *args):
        raise RuntimeError("stage down")

    monkeypatch.setattr(control, "_mpris_call_pydbus", boom)
    monkeypatch.setattr(control, "_mpris_call_dbuspython", boom)
    monkeypatch.setattr(control, "_mpris_call_cli", boom)
    with caplog.at_level("WARNING", logger="daemon.control.linux"):
        assert control.play() is False  # defined fallback via _safe
    stage_warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "MPRIS stage" in r.message]
    assert len(stage_warnings) == 3  # exactly one WARNING per stage
    assert {r.message.split("stage ")[1].split(" ")[0] for r in stage_warnings} == {"pydbus", "dbus-python", "cli"}
    # throttled: a second failing call logs no additional stage WARNINGs
    caplog.clear()
    with caplog.at_level("WARNING", logger="daemon.control.linux"):
        assert control.play() is False
    assert not [r for r in caplog.records if r.levelno == logging.WARNING and "MPRIS stage" in r.message]


def test_mpris_chain_import_failure_skips_directly_to_next_importable(monkeypatch):
    control = _reset_mpris_chain(monkeypatch, has_pydbus=False, has_dbus=True)
    called = []

    def fake_dbuspython(method, *args):
        called.append(method)
        return "Stopped"

    monkeypatch.setattr(control, "_mpris_call_dbuspython", fake_dbuspython)
    monkeypatch.setattr(control, "_mpris_call_pydbus", lambda *a, **k: (_ for _ in ()).throw(AssertionError("pydbus must be skipped on import failure")))
    assert control._mpris_call("org.mpris.MediaPlayer2.Player.PlaybackStatus") == "Stopped"
    assert called == ["org.mpris.MediaPlayer2.Player.PlaybackStatus"]


def test_mpris_chain_sticky_stage_failure_continues_with_next(monkeypatch):
    control = _reset_mpris_chain(monkeypatch)
    monkeypatch.setattr(control, "_mpris_call_pydbus", lambda method, *args: "Playing")
    monkeypatch.setattr(control, "_mpris_call_dbuspython", lambda method, *args: "Playing-dbus")
    assert control._mpris_call("PlaybackStatus") == "Playing"
    assert control._sticky_mpris_stage == "pydbus"

    def boom(method, *args):
        raise RuntimeError("pydbus died at runtime")

    monkeypatch.setattr(control, "_mpris_call_pydbus", boom)
    # sticky pydbus fails again -> chain continues with dbus-python
    assert control._mpris_call("PlaybackStatus") == "Playing-dbus"
    assert control._sticky_mpris_stage == "dbus-python"


# --- D-102: get_state reports MPRIS Shuffle/LoopStatus as shuffle/loop ---


def test_linux_get_state_reports_shuffle_and_loop(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "read_position_ms", lambda: 1000)

    def fake_call(method, *args):
        if method.endswith("PlaybackStatus"):
            return "Playing"
        if method.endswith("Metadata"):
            return {"xesam:title": "T", "xesam:artist": ["A"], "mpris:length": 200000}
        if method.endswith("Shuffle"):
            return True
        if method.endswith("LoopStatus"):
            return "Playlist"
        raise AssertionError(method)

    monkeypatch.setattr(control, "_mpris_call", fake_call)
    state = control.get_state()
    assert state["shuffle"] is True
    assert state["loop"] == "playlist"  # MPRIS "Playlist" -> "playlist"
    assert state["playing"] is True and state["title"] == "T"


def test_linux_get_state_shuffle_loop_none_when_unreadable(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "read_position_ms", lambda: 1000)

    def fake_call(method, *args):
        if method.endswith("PlaybackStatus"):
            return "Playing"
        if method.endswith("Metadata"):
            return {"xesam:title": "T", "xesam:artist": ["A"], "mpris:length": 200000}
        raise RuntimeError("property not found")  # Shuffle/LoopStatus unreadable

    monkeypatch.setattr(control, "_mpris_call", fake_call)
    state = control.get_state()
    assert state["shuffle"] is None and state["loop"] is None  # never crashes the rest
    assert state["playing"] is True and state["title"] == "T"


def test_linux_get_state_loop_mapping(monkeypatch):
    from daemon.control import linux as control

    monkeypatch.setattr(control, "read_position_ms", lambda: 0)
    base = {"PlaybackStatus": "Paused", "Metadata": {"xesam:title": "T"}}
    for raw, expected in (("None", "off"), ("Track", "track"), ("Playlist", "playlist"), ("Garbage", None)):
        def fake_call(method, _raw=raw, *args):
            if method.endswith("PlaybackStatus"):
                return "Paused"
            if method.endswith("Metadata"):
                return {"xesam:title": "T"}
            if method.endswith("Shuffle"):
                return False
            if method.endswith("LoopStatus"):
                return _raw
            raise AssertionError(method)

        monkeypatch.setattr(control, "_mpris_call", fake_call)
        assert control.get_state()["loop"] == expected


def test_parse_cli_property_boolean_forms():
    from daemon.control import linux as control

    assert control._parse_cli_property('   b true\n', "busctl") is True
    assert control._parse_cli_property("   b false\n", "busctl") is False
    assert control._parse_cli_property("(<true>,)", "gdbus") is True
    assert control._parse_cli_property("(<false>,)", "gdbus") is False
    assert control._parse_cli_property("variant       boolean true", "dbus-send") is True
    assert control._parse_cli_property("variant       boolean false", "dbus-send") is False


def test_windows_get_state_shuffle_loop_always_null():
    from daemon.control import windows as wcontrol

    # on a non-Windows runner the SMTC import fails -> defined fallback with nulls
    state = wcontrol.get_state()
    assert state["shuffle"] is None and state["loop"] is None


# --- D-103: listener commands next / set_shuffle / set_loop ---


class FakeControlFull(FakeControl):
    def next(self):
        self.calls.append("next")
        return True

    def set_shuffle(self, state):
        self.calls.append(("set_shuffle", state))
        return True

    def set_loop(self, mode):
        self.calls.append(("set_loop", mode))
        return True


def test_listener_next_set_shuffle_set_loop_commands():
    config = FakeConfig()
    control = FakeControlFull()
    c = TestClient(create_listener(config, control, FakeDevices()))
    h = {"X-Device-Token": config.device_token}
    r = c.post("/command", json={"command": "next", "args": {}}, headers=h)
    assert r.json()["ok"] is True and "state" in r.json()
    r = c.post("/command", json={"command": "set_shuffle", "args": {"state": True}}, headers=h)
    assert r.json()["ok"] is True
    r = c.post("/command", json={"command": "set_loop", "args": {"mode": "playlist"}}, headers=h)
    assert r.json()["ok"] is True
    assert control.calls == ["next", ("set_shuffle", True), ("set_loop", "playlist")]


def test_listener_unsupported_platform_without_control_method(listener_client):
    # FakeControl has no next/set_shuffle/set_loop -> defined unsupported_platform error
    client, config = listener_client
    h = {"X-Device-Token": config.device_token}
    for cmd, args in (("next", {}), ("set_shuffle", {"state": True}), ("set_loop", {"mode": "off"})):
        r = client.post("/command", json={"command": cmd, "args": args}, headers=h)
        body = r.json()
        assert body["ok"] is False and body["error"]["code"] == "unsupported_platform", cmd


def test_linux_next_set_shuffle_set_loop(monkeypatch):
    from daemon.control import linux as control

    calls = {"call": [], "set": []}
    monkeypatch.setattr(control, "_mpris_call", lambda m, *a: calls["call"].append(m) or True)
    monkeypatch.setattr(control, "_mpris_set_property", lambda p, v: calls["set"].append((p, v)) or True)
    assert control.next() is True
    assert control.set_shuffle(True) is True
    assert control.set_shuffle(False) is True
    assert control.set_loop("playlist") is True
    assert control.set_loop("off") is True
    assert control.set_loop("bogus") is False  # unknown mode -> False, no D-Bus call
    assert calls["call"] == ["Next"]
    assert calls["set"] == [("Shuffle", True), ("Shuffle", False), ("LoopStatus", "Playlist"), ("LoopStatus", "None")]


def test_linux_set_shuffle_failure_returns_false(monkeypatch):
    from daemon.control import linux as control

    def boom(prop, value):
        raise RuntimeError("no binding")

    monkeypatch.setattr(control, "_mpris_set_property", boom)
    assert control.set_shuffle(True) is False  # _safe fallback, never raises


def test_d500_heartbeat_payload_carries_daemon_version():
    # D-500: every heartbeat payload carries daemon_version (read from daemon/VERSION, V-01)
    from daemon.heartbeat import build_payload
    from daemon.version import get_version

    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False)
    assert payload["daemon_version"] == get_version()
    payload_heavy = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=True)
    assert payload_heavy["daemon_version"] == get_version()


async def test_heartbeat_anchor_ts_after_varying_get_state_latency_d507():
    # D-507a: with varying get_state latency (100..500 ms Linux subprocess chain) every
    # anchor timestamp passed by the loop must be the post-get_state time; the pre-fix
    # loop passed the loop-start time taken before the call, which made the interpolated
    # block indices jump at every anchor renewal and left periodic gaps (dedup)
    from daemon.heartbeat import heartbeat_loop

    clock = FakeClock()
    latencies = [0.1, 0.5, 0.25, 0.4, 0.15]
    state = {"beat": 0}

    class VaryingLatencyControl:
        def __init__(self):
            self.spans = []  # (t_before, t_after) of every get_state call

        def get_state(self):
            before = clock.t
            lat = latencies[state["beat"] % len(latencies)]
            state["beat"] += 1
            clock.t += lat  # subprocess chain latency
            self.spans.append((before, clock.t))
            return {"playing": True, "title": "T", "artist": "A", "position_ms": int((clock.t - 1000) * 1000)}

    class AnchorCapture:
        def __init__(self):
            self.anchors = []
            self.invalidated = 0
            self.output_latency_ms = 0.0  # D-538

        def set_output_latency_ms(self, ms):
            self.output_latency_ms = ms  # D-538

        def sync_playback(self, playback):
            pass

        def set_anchor(self, position_ms, monotonic_ts=None):
            self.anchors.append((position_ms, monotonic_ts))

        def invalidate_anchor(self):
            self.invalidated += 1

        def set_requested(self, requested):
            pass

        def set_target_blocks(self, blocks):
            pass

        def ensure_started(self):
            pass

        def samples_since(self, ack_max):
            return []

        def ack(self, max_idx):
            pass

        def discard_pending(self):
            pass

        def take_pending_as_prev(self):  # D-545
            pass

        def prev_samples(self):  # D-545
            return []

        def ack_prev(self):  # D-545
            pass

    cap = AnchorCapture()
    sends = []

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append(clock.t)
        return {"ok": True}

    control = VaryingLatencyControl()
    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), control, FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(20000):
            if len(sends) >= 5:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    assert len(cap.anchors) >= 4
    # every anchor ts must be the clock AFTER its get_state call, never the pre-call
    # loop-start time (one anchor per loop iteration, same order as get_state calls)
    for (pos, ts), (t_before, t_after) in zip(cap.anchors, control.spans):
        assert ts is not None and abs(ts - t_after) < 1e-9, f"anchor ts {ts} must be post-get_state {t_after} (pre-call {t_before}): {cap.anchors}"
        assert ts > t_before


async def test_d516_persistent_heartbeat_client_reused_and_closed():
    # D-516a: one persistent httpx.AsyncClient per process for all heartbeat beats
    # (keep-alive) instead of a new client per beat; close_http_client closes it
    import daemon.heartbeat as hb
    from daemon.heartbeat import send_heartbeat

    created = {"n": 0}
    original = httpx.AsyncClient

    class CountingClient(original):
        def __init__(self, *a, **kw):
            created["n"] += 1
            kw["transport"] = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
            super().__init__(*a, **kw)

    hb.httpx.AsyncClient = CountingClient
    hb._http_client = None
    try:
        await send_heartbeat(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False)
        await send_heartbeat(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=False)
        await send_heartbeat(FakeConfig(), FakeControl(), FakeDevices(), "running", include_heavy=True)
        assert created["n"] == 1, f"D-516: expected ONE persistent client, got {created['n']}"
        assert hb._http_client is not None and not hb._http_client.is_closed
        await hb.close_http_client()
        assert hb._http_client is None
    finally:
        hb._http_client = None
        hb.httpx.AsyncClient = original


async def test_d516_listener_waveform_record_command():
    # D-516b: the new listener command waveform_record is whitelisted and drives the
    # capture exactly like the heartbeat field (args identical); without a capture it
    # is a defined error, unknown commands stay rejected
    from daemon.listener import ALLOWED_COMMANDS, create_listener

    assert "waveform_record" in ALLOWED_COMMANDS

    class StubCapture:
        def __init__(self):
            self.requested = False
            self.started = False
            self.targets = "unset"

        def set_target_blocks(self, blocks):
            self.targets = None if blocks is None else set(blocks)

        def set_requested(self, requested):
            self.requested = requested

        def ensure_started(self):
            self.started = True

        def analysis(self):
            return {"track_key": None, "track_mode": None, "bpm": None}  # D-519

        def final_analysis(self):
            return {"track_key": None, "track_mode": None, "bpm": None}  # D-524

        def reset_analysis(self):
            pass  # D-519

    cap = StubCapture()
    app = create_listener(FakeConfig(), FakeControl(), FakeDevices(), capture=cap)
    from fastapi.testclient import TestClient

    client = TestClient(app)
    headers = {"X-Device-Token": FakeConfig().device_token}
    # partial_refetch -> missing_blocks become the target set
    r = client.post("/command", json={"command": "waveform_record", "args": {"spotify_track_id": "t1", "duration_ms": 1000, "mode": "partial_refetch", "missing_blocks": [3, 4]}}, headers=headers)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert cap.requested is True and cap.started is True and cap.targets == {3, 4}
    # other modes -> capture everything (target None)
    r = client.post("/command", json={"command": "waveform_record", "args": {"spotify_track_id": "t1", "duration_ms": 1000, "mode": "initial"}}, headers=headers)
    assert r.json()["ok"] is True and cap.targets is None
    # no capture -> defined error, unknown command still rejected
    app2 = create_listener(FakeConfig(), FakeControl(), FakeDevices(), capture=None)
    r = TestClient(app2).post("/command", json={"command": "waveform_record", "args": {"spotify_track_id": "t1"}}, headers=headers)
    assert r.json()["ok"] is False and r.json()["error"]["code"] == "no_capture"
    r = client.post("/command", json={"command": "bogus"}, headers=headers)
    assert r.json()["ok"] is False and r.json()["error"]["code"] == "unknown_command"



# --- D-538: output latency compensation (config, providers, heartbeat wiring) ---


def test_config_waveform_latency_default_zero(monkeypatch, tmp_path):
    _write_toml(monkeypatch, tmp_path)
    assert DaemonConfig.from_toml().waveform_latency_compensation_ms == 0.0


def test_config_waveform_latency_toml_float_and_clamp(monkeypatch, tmp_path):
    _write_toml(monkeypatch, tmp_path, "waveform_latency_compensation_ms = 123.5\n")
    assert DaemonConfig.from_toml().waveform_latency_compensation_ms == 123.5
    _write_toml(monkeypatch, tmp_path, "waveform_latency_compensation_ms = -10\n")
    assert DaemonConfig.from_toml().waveform_latency_compensation_ms == 0.0  # clamped to 0
    _write_toml(monkeypatch, tmp_path, "waveform_latency_compensation_ms = 99999\n")
    assert DaemonConfig.from_toml().waveform_latency_compensation_ms == 5000.0  # clamped to 5000
    _write_toml(monkeypatch, tmp_path, 'waveform_latency_compensation_ms = "abc"\n')
    assert DaemonConfig.from_toml().waveform_latency_compensation_ms == 0.0  # non-numeric -> default


def test_config_waveform_latency_from_toml(tmp_path, monkeypatch):
    _write_toml(monkeypatch, tmp_path, "waveform_latency_compensation_ms = 250.5\n")
    assert DaemonConfig.from_toml().waveform_latency_compensation_ms == 250.5


# pactl list sinks fixture of the user's Logitech G933 dongle under PipeWire:
# Latency 0 usec (pipewire-pactl shim artifact), node.max-latency 16384/48000,
# ALSA ring buffer 512 * 64 frames at 48000 Hz
PACTL_SINKS_G933_PIPEWIRE = """Sink #0
\tState: RUNNING
\tName: alsa_output.usb-Logitech_G933-00.analog-stereo
\tDescription: G933 Gaming Headset
\tDriver: module-alsa-card.c
\tSample Specification: s16le 2ch 48000Hz
\tLatency: 0 usec
\tProperties:
\t\tdevice.description = "G933 Gaming Headset"
\t\tapi.alsa.period-size = "512"
\t\tapi.alsa.period-num = "64"
\t\tnode.max-latency = "16384/48000"
"""

PACTL_SINKS_PULSEAUDIO = """Sink #0
\tState: RUNNING
\tName: alsa_output.pci-0000_00_1b.0.analog-stereo
\tDescription: Built-in Audio
\tSample Specification: s16le 2ch 44100Hz
\tLatency: 123456 usec
\tProperties:
\t\tdevice.description = "Built-in Audio"
\t\tnode.max-latency = "16384/48000"
"""

PACTL_SINKS_RINGBUFFER_ONLY = """Sink #0
\tState: SUSPENDED
\tName: alsa_output.usb-Generic-00.analog-stereo
\tDescription: Generic USB
\tSample Specification: s16le 2ch 48000Hz
\tLatency: 0 usec
\tProperties:
\t\tapi.alsa.period-size = "512"
\t\tapi.alsa.period-num = "64"
"""

PACTL_SINKS_EMPTY = """Sink #0
\tState: SUSPENDED
\tName: bluez_sink.00_11_22_33_44_55.a2dp_sink
\tDescription: Bluetooth Speaker
"""


def _patch_pactl_sinks(monkeypatch, devices, list_sinks, default_sink):
    def fake_pactl(*args):
        if args == ("get-default-sink",):
            return default_sink + "\n"
        if args == ("list", "sinks"):
            return list_sinks
        raise AssertionError(f"unexpected pactl args: {args}")

    monkeypatch.setattr(devices, "_pactl", fake_pactl)


def test_linux_default_output_latency_pipewire_node_max_latency(monkeypatch):
    from daemon.devices import linux as devices

    _patch_pactl_sinks(monkeypatch, devices, PACTL_SINKS_G933_PIPEWIRE, "alsa_output.usb-Logitech_G933-00.analog-stereo")
    info = devices.default_output_latency()
    assert info["sink"] == "alsa_output.usb-Logitech_G933-00.analog-stereo"
    assert info["estimate_ms"] == pytest.approx(16384 / 48000 * 1000)  # 341.33 ms
    assert info["source"] == "node.max-latency"
    assert info["details"]["node.max-latency"] == "16384/48000"
    assert info["details"]["api.alsa.period-size"] == "512"
    assert info["details"]["rate_hz"] == 48000


def test_linux_default_output_latency_pulseaudio_latency_field_wins(monkeypatch):
    from daemon.devices import linux as devices

    _patch_pactl_sinks(monkeypatch, devices, PACTL_SINKS_PULSEAUDIO, "alsa_output.pci-0000_00_1b.0.analog-stereo")
    info = devices.default_output_latency()
    assert info["estimate_ms"] == pytest.approx(123.456)  # 123456 usec / 1000
    assert info["source"] == "pactl-latency"  # precedence over node.max-latency


def test_linux_default_output_latency_alsa_ringbuffer_fallback(monkeypatch, tmp_path):
    from daemon.devices import linux as devices

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))  # isolate the D-596 state file
    monkeypatch.setattr(devices, "_alsa_factor_override", None)  # restored at teardown
    _patch_pactl_sinks(monkeypatch, devices, PACTL_SINKS_RINGBUFFER_ONLY, "alsa_output.usb-Generic-00.analog-stereo")
    info = devices.default_output_latency()
    # D-596: damped by the calibrated factor 0.5 (raw 682.67 ms -> 341.33 ms)
    assert info["estimate_ms"] == pytest.approx(512 * 64 / 48000 * 1000 * 0.5)
    assert info["source"] == "alsa-ring-buffer"
    assert info["details"]["raw_ms"] == pytest.approx(512 * 64 / 48000 * 1000)
    assert info["details"]["factor"] == pytest.approx(0.5)


# --- D-596: alsa-ring-buffer damping factor (calibrated, cached in the state file) ---


def test_d596_alsa_factor_config_override_and_cache(tmp_path, monkeypatch):
    from daemon.devices import linux as devices

    monkeypatch.setattr(devices, "_alsa_factor_override", None)  # restored at teardown
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    devices.set_alsa_ring_buffer_latency_factor(0.25)
    assert devices._alsa_factor() == pytest.approx(0.25)
    # explicit override wins over cache
    devices.save_cached_alsa_factor(0.9, "test")
    assert devices._alsa_factor() == pytest.approx(0.25)
    devices.set_alsa_ring_buffer_latency_factor(None)
    assert devices._alsa_factor() == pytest.approx(0.9)  # cached value from the state file
    # clamped on load
    devices.save_cached_alsa_factor(99.0, "test")
    assert devices._alsa_factor() == 1.0
    (tmp_path / "lan-playlist-daemon" / "latency_state.json").write_text("{broken")
    assert devices._alsa_factor() == pytest.approx(0.5)  # unreadable cache -> calibrated default


def test_d596_factor_measured_once_against_pactl_latency_transient(tmp_path, monkeypatch, caplog):
    from daemon.devices import linux as devices

    monkeypatch.setattr(devices, "_alsa_factor_override", None)  # restored at teardown
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    # PulseAudio sink WITH ring-buffer properties (rate 44100 Hz): pactl latency
    # 123456 usec = 123.456 ms, ring raw = 512*64/44100*1000 = 742.04 ms
    # -> measured factor = 123.456/742.04 ~ 0.1664
    sinks = PACTL_SINKS_PULSEAUDIO.replace(
        '\t\tnode.max-latency = "16384/48000"',
        '\t\tnode.max-latency = "16384/48000"\n\t\tapi.alsa.period-size = "512"\n\t\tapi.alsa.period-num = "64"',
    )
    _patch_pactl_sinks(monkeypatch, devices, sinks, "alsa_output.pci-0000_00_1b.0.analog-stereo")
    with caplog.at_level(logging.INFO, logger="daemon.devices.linux"):
        info = devices.default_output_latency()
    assert info["source"] == "pactl-latency"  # source (a) still wins for the estimate
    expected = 123.456 / (512 * 64 / 44100 * 1000)
    assert devices.load_cached_alsa_factor() == pytest.approx(expected, rel=1e-3)
    assert any("factor measured" in r.message for r in caplog.records)
    # second call: cache present -> no re-measurement
    caplog.clear()
    devices.default_output_latency()
    assert not any("factor measured" in r.message for r in caplog.records)


def test_d596_config_alsa_factor_toml_only(monkeypatch, tmp_path):
    _write_toml(monkeypatch, tmp_path)
    assert DaemonConfig.from_toml().alsa_ring_buffer_latency_factor is None
    _write_toml(monkeypatch, tmp_path, "alsa_ring_buffer_latency_factor = 0.33\n")
    assert DaemonConfig.from_toml().alsa_ring_buffer_latency_factor == pytest.approx(0.33)
    _write_toml(monkeypatch, tmp_path, 'alsa_ring_buffer_latency_factor = "abc"\n')
    assert DaemonConfig.from_toml().alsa_ring_buffer_latency_factor is None  # non-numeric -> None
    _write_toml(monkeypatch, tmp_path, "alsa_ring_buffer_latency_factor = 0.42\n")
    assert DaemonConfig.from_toml().alsa_ring_buffer_latency_factor == pytest.approx(0.42)


def test_linux_default_output_latency_empty_block_is_zero_none_source(monkeypatch):
    from daemon.devices import linux as devices

    _patch_pactl_sinks(monkeypatch, devices, PACTL_SINKS_EMPTY, "bluez_sink.00_11_22_33_44_55.a2dp_sink")
    info = devices.default_output_latency()
    assert info["estimate_ms"] == 0.0
    assert info["source"] == "none"
    assert info["sink"] == "bluez_sink.00_11_22_33_44_55.a2dp_sink"


def test_linux_default_output_latency_never_raises(monkeypatch):
    from daemon.devices import linux as devices

    def boom(*args):
        raise RuntimeError("no audio server")

    monkeypatch.setattr(devices, "_pactl", boom)
    assert devices.default_output_latency() is None  # defined None state


def test_linux_list_devices_strips_internal_latency_fields(monkeypatch):
    from daemon.devices import linux as devices

    _patch_pactl_sinks(monkeypatch, devices, PACTL_SINKS_G933_PIPEWIRE, "alsa_output.usb-Logitech_G933-00.analog-stereo")
    result = devices.list_devices()
    assert result == [{"id": "alsa_output.usb-Logitech_G933-00.analog-stereo", "name": "G933 Gaming Headset", "is_default": True}]


def test_windows_default_output_latency_injected_query_never_imports_sounddevice(monkeypatch):
    from daemon.devices import windows as devices

    # sys.modules["sounddevice"] = None makes any real `import sounddevice` raise
    # ImportError, so this passes only if the injected query path never imports it (S-03)
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    info = devices.default_output_latency(
        query=lambda: {"device": 3, "name": "Headphones (G933)", "default_high_output_latency_s": 0.0417}
    )
    assert info["sink"] == "Headphones (G933)"
    assert info["estimate_ms"] == pytest.approx(41.7)
    assert info["source"] == "sounddevice-default-high-output-latency"
    assert info["details"]["device"] == 3


def test_windows_default_output_latency_query_failure_returns_none():
    from daemon.devices import windows as devices

    def boom():
        raise RuntimeError("no device")

    assert devices.default_output_latency(query=boom) is None
    info = devices.default_output_latency(query=lambda: {"device": None, "name": None, "default_high_output_latency_s": 0.0})
    assert info["estimate_ms"] == 0.0
    assert info["sink"] is None


class _D538LatencyCapture:
    """Minimal capture stub for the D-538 heartbeat wiring tests."""

    def __init__(self):
        self.latency_ms = None
        self.loopback_available = True

    def set_output_latency_ms(self, ms):
        self.latency_ms = ms

    def set_anchor(self, position_ms, monotonic_ts=None):
        pass

    def invalidate_anchor(self):
        pass

    def set_requested(self, requested):
        pass

    def ensure_started(self):
        pass

    def sync_playback(self, playback):
        pass

    def samples_since(self, ack_max):
        return []

    def ack(self, max_idx):
        pass

    def discard_pending(self):
        pass

    def take_pending_as_prev(self):  # D-545
        pass

    def prev_samples(self):  # D-545
        return []

    def ack_prev(self):  # D-545
        pass

    def analysis(self):
        return {"track_key": None, "track_mode": None, "bpm": None}

    def final_analysis(self):
        return {"track_key": None, "track_mode": None, "bpm": None}

    def reset_analysis(self):
        pass

    def set_target_blocks(self, blocks):
        pass


class _D538Devices(FakeDevices):
    """Devices stub with a switchable default sink and an injectable provider."""

    def __init__(self, default="sinkA", estimate=341.33):
        self.default = default
        self.estimate = estimate
        self.provider_calls = 0

    def list_devices(self):
        return [{"id": self.default, "name": self.default.upper(), "is_default": True}]

    def default_output_latency(self):
        self.provider_calls += 1
        return {"sink": self.default, "estimate_ms": self.estimate, "source": "node.max-latency", "details": {"node.max-latency": "16384/48000"}}


async def _d538_drive(clock, sends, cfg, control, devices, cap, max_beats):
    from daemon.heartbeat import heartbeat_loop

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "include_heavy": include_heavy})
        return {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(cfg, control, devices, lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
    )
    try:
        for _ in range(20000):
            if len(sends) >= max_beats:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


async def test_d538_start_query_applied_with_surcharge_and_logged(caplog):
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 1.0
    cfg.waveform_latency_compensation_ms = 100.0
    devices = _D538Devices(default="sinkA", estimate=341.33)
    cap = _D538LatencyCapture()
    sends = []
    with caplog.at_level(logging.INFO):
        await _d538_drive(clock, sends, cfg, ScriptedControl(clock), devices, cap, max_beats=2)
    # effective = estimate + surcharge, applied at daemon start
    assert cap.latency_ms == pytest.approx(441.33)
    assert devices.provider_calls >= 1  # start query (+ one play-start refresh on the first playing beat)
    start_logs = [r for r in caplog.records if "waveform output latency" in r.message and "sink=sinkA" in r.message and "effective_ms=441.33" in r.message]
    assert start_logs, [r.message for r in caplog.records]
    assert any("surcharge_ms=100.00" in r.message and "source=node.max-latency" in r.message for r in start_logs)


async def test_d538_heavy_beat_default_sink_change_triggers_provider_and_log(caplog):
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 0.5  # beats every 2 clock steps; heavy every 30th beat
    cfg.waveform_latency_compensation_ms = 0.0
    devices = _D538Devices(default="sinkA", estimate=100.0)
    cap = _D538LatencyCapture()
    sends = []
    with caplog.at_level(logging.INFO):
        # drive until the 31st beat (beat_count 30 -> heavy): switch the default at beat 15
        task_sends = sends

        async def drive():
            nonlocal_sends = task_sends

            async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
                nonlocal_sends.append({"t": clock.t, "include_heavy": include_heavy})
                if len(nonlocal_sends) == 16:
                    devices.default = "sinkB"
                    devices.estimate = 250.0
                return {"ok": True}

            from daemon.heartbeat import heartbeat_loop

            task = asyncio.ensure_future(
                heartbeat_loop(cfg, ScriptedControl(clock), devices, lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
            )
            try:
                for _ in range(20000):
                    if len(nonlocal_sends) >= 32:
                        break
                    await asyncio.sleep(0)
            finally:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        await drive()
    heavy = [s for s in sends if s["include_heavy"]]
    assert len(heavy) >= 2  # beat 0 and beat 30
    change_logs = [r for r in caplog.records if "default sink changed sinkA -> sinkB" in r.message]
    assert len(change_logs) == 1  # exactly one change log at the heavy beat after the switch
    assert "effective_ms=250.00" in change_logs[0].message
    assert cap.latency_ms == pytest.approx(250.0)  # new sink's estimate applied
    # no further change logs -> no log spam while the default stays sinkB
    assert len([r for r in caplog.records if "default sink changed" in r.message]) == 1


async def test_d538_heavy_beat_same_default_no_query_no_log(caplog):
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 0.5
    cfg.waveform_latency_compensation_ms = 0.0
    devices = _D538Devices(default="sinkA", estimate=100.0)  # default never changes
    cap = _D538LatencyCapture()
    sends = []
    with caplog.at_level(logging.INFO):
        await _d538_drive(clock, sends, cfg, ScriptedControl(clock), devices, cap, max_beats=32)
    heavy = [s for s in sends if s["include_heavy"]]
    assert len(heavy) >= 2
    assert not [r for r in caplog.records if "default sink changed" in r.message]
    # provider calls: start (1) + play-start refresh on the first playing beat (1); no heavy-beat queries
    assert devices.provider_calls == 2


async def test_d538_play_start_refresh_applies_and_logs_only_on_effective_change(caplog):
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.heartbeat_interval_sec = 1.0
    cfg.waveform_latency_compensation_ms = 0.0
    devices = _D538Devices(default="sinkA", estimate=100.0)
    cap = _D538LatencyCapture()
    control = ScriptedControl(clock, title_t=1002.0)  # track change (play start of B) at t=1002
    sends = []

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "include_heavy": include_heavy, "playback": playback})
        if len(sends) == 2:
            devices.estimate = 200.0  # provider reports a new estimate before the flip beat (title B at t=1002)
        return {"ok": True}

    from daemon.heartbeat import heartbeat_loop

    with caplog.at_level(logging.INFO):
        task = asyncio.ensure_future(
            heartbeat_loop(cfg, control, devices, lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap)
        )
        try:
            for _ in range(20000):
                if len(sends) >= 4:
                    break
                await asyncio.sleep(0)
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
    # a track change happened while playing -> play-start refresh ran and the effective
    # value changed 100 -> 200, so exactly one "updated" log with the new value
    updated = [r for r in caplog.records if "waveform output latency updated" in r.message]
    assert len(updated) == 1
    assert "effective_ms=200.00" in updated[0].message
    assert cap.latency_ms == pytest.approx(200.0)


# --- D-610 (P4): real loopback latency probe (waveform_latency_mode) ---


def test_d610_normalize_mode_and_invalid_fallback():
    from daemon.latency_probe import LatencyProbe, normalize_mode, DEFAULT_LATENCY_MODE, LATENCY_MODES

    assert LATENCY_MODES == ("click", "passive", "lazy", "hybrid", "active")
    assert DEFAULT_LATENCY_MODE == "active"
    assert normalize_mode("click") == "click"
    assert normalize_mode(" ACTIVE ") == "active"
    assert normalize_mode("bogus") == "active"  # invalid -> default
    assert normalize_mode(None) == "active"
    probe = LatencyProbe(mode="bogus", open_monitor=lambda: None, click_player=lambda: None)
    assert probe.mode == "active"


def test_d610_config_latency_mode_toml_and_invalid(monkeypatch, tmp_path):
    from daemon.config import DaemonConfig

    _write_toml(monkeypatch, tmp_path, "waveform_latency_mode = 'hybrid'\n")
    assert DaemonConfig.from_toml().waveform_latency_mode == "hybrid"
    _write_toml(monkeypatch, tmp_path, "waveform_latency_mode = 'bogus'\n")
    assert DaemonConfig.from_toml().waveform_latency_mode == "active"  # invalid -> default
    _write_toml(monkeypatch, tmp_path, "waveform_latency_mode = 'click'\n")
    assert DaemonConfig.from_toml().waveform_latency_mode == "click"
    _write_toml(monkeypatch, tmp_path)
    assert DaemonConfig.from_toml().waveform_latency_mode == "active"  # default


def test_d610_ttfb_measurement_logs_and_caches(tmp_path, caplog):
    import numpy as np

    from daemon.latency_probe import LatencyProbe, load_cached_latency

    class Clock:
        t = 0.0

        def monotonic(self):
            return self.t

    clock = Clock()

    class Mon:
        def read(self, frames):
            clock.t += 1.8  # 1.8 s until the first byte arrives
            return np.zeros(int(frames) * 2), False

        def close(self):
            pass

    state = tmp_path / "latency_state.json"
    state.write_text('{"alsa_ring_buffer_latency_factor": 0.5}')  # D-596 key must survive
    probe = LatencyProbe(mode="active", monotonic=clock.monotonic, state_path=state, open_monitor=lambda: Mon())
    with caplog.at_level(logging.INFO):
        ms = probe.measure_start()
    assert ms == pytest.approx(1800.0)
    assert load_cached_latency(state) == pytest.approx(1800.0)
    import json as _json

    data = _json.loads(state.read_text())
    assert data["alsa_ring_buffer_latency_factor"] == 0.5  # existing cache entry kept
    assert data["loopback_latency_method"] == "active/start"
    assert any("loopback latency measured: 1800.00 ms" in r.getMessage() for r in caplog.records)
    # passive mode has nothing to measure at start
    probe_passive = LatencyProbe(mode="passive", state_path=state, open_monitor=lambda: Mon(), click_player=lambda: None)
    assert probe_passive.measure_start() is None


def test_d610_click_and_hybrid_and_lazy_remeasure(tmp_path):
    import numpy as np

    from daemon.latency_probe import LatencyProbe

    class Clock:
        t = 0.0

        def monotonic(self):
            return self.t

    clock = Clock()
    clicks = []

    def click():
        clicks.append(clock.t)

    class Mon:
        def __init__(self):
            self.reads = 0

        def read(self, frames):
            self.reads += 1
            clock.t += 0.02
            arr = np.zeros(int(frames) * 2)
            if self.reads >= 3:  # onset after 3 reads (~60 ms)
                arr[:] = 0.5
            return arr, False

        def close(self):
            pass

    # click mode: start measurement = click onset
    probe = LatencyProbe(mode="click", monotonic=clock.monotonic, state_path=tmp_path / "s.json", open_monitor=Mon, click_player=click)
    assert probe.measure_start() == pytest.approx(60.0, abs=1.0)
    # hybrid: start = ttfb, re-measure in the window = click
    clock.t = 0.0
    probe_h = LatencyProbe(mode="hybrid", monotonic=clock.monotonic, state_path=tmp_path / "s2.json", open_monitor=Mon, click_player=click)
    assert probe_h.measure_start() == pytest.approx(20.0)  # ttfb = one read of 20 ms
    clock.t = 0.0
    assert probe_h.remeasure_before_song_end(100000, 120000) is None  # 20 s before end -> no-op
    assert probe_h.remeasure_before_song_end(116000, 120000) == pytest.approx(60.0, abs=1.0)  # 4 s before end -> click
    # lazy: no re-measure before the song end
    probe_l = LatencyProbe(mode="lazy", monotonic=clock.monotonic, state_path=tmp_path / "s3.json", open_monitor=Mon, click_player=click)
    assert probe_l.remeasure_before_song_end(119900, 120000) is None
    # active: re-measure = ttfb
    clock.t = 0.0
    probe_a = LatencyProbe(mode="active", monotonic=clock.monotonic, state_path=tmp_path / "s4.json", open_monitor=Mon, click_player=click)
    assert probe_a.remeasure_before_song_end(119000, 120000) == pytest.approx(20.0)
    assert probe_a.remeasure_before_song_end(0, 120000) is None


class _D610Probe:
    """Scripted probe stub: measure_start returns a fixed value, remeasure records calls."""

    def __init__(self, start_ms=1900.0, re_ms=2100.0):
        self.start_ms = start_ms
        self.re_ms = re_ms
        self.remeasure_calls = []
        self.mode = "active"

    def measure_start(self):
        return self.start_ms

    def remeasure_before_song_end(self, position_ms, duration_ms):
        self.remeasure_calls.append((position_ms, duration_ms))
        return self.re_ms


class _D610Capture:
    """Minimal capture stub recording drain latency + anchor order."""

    def __init__(self):
        self.latency_ms = None
        self.drain_latency_ms = None
        self.order = []
        self.loopback_available = True
        self.pending = {}

    def set_output_latency_ms(self, ms):
        self.latency_ms = ms

    def output_latency_ms(self):
        return 500.0  # effective (config-corrected) latency

    def set_anchor(self, position_ms, monotonic_ts=None):
        pass

    def invalidate_anchor(self):
        self.order.append("invalidate_anchor")

    def set_requested(self, requested):
        pass

    def ensure_started(self):
        pass

    def sync_playback(self, playback):
        pass

    def samples_since(self, ack_max):
        return []

    def ack(self, max_idx):
        pass

    def discard_pending(self):
        pass

    def take_pending_as_prev(self):
        self.order.append("take_pending_as_prev")

    def drain_tail(self, max_blocks=50, latency_ms=None):
        self.order.append("drain_tail")
        self.drain_latency_ms = latency_ms
        return 0

    def prev_samples(self):
        return []

    def ack_prev(self):
        pass

    def analysis(self):
        return {"track_key": None, "track_mode": None, "bpm": None}

    def final_analysis(self):
        return {"track_key": None, "track_mode": None, "bpm": None}

    def reset_analysis(self):
        pass

    def set_target_blocks(self, blocks):
        pass


async def test_d610_heartbeat_measures_at_start_uses_measured_for_drain_and_remeasures():
    from daemon.heartbeat import heartbeat_loop

    clock = FakeClock()
    cap = _D610Capture()
    probe = _D610Probe(start_ms=1900.0, re_ms=2100.0)
    sends = []

    class Ctrl:
        def get_state(self):
            # song A until t=1001.5 with position near the end of a 200 s song, then song B
            if clock.t < 1001.5:
                return {"playing": True, "title": "A", "artist": "X", "position_ms": 196000}
            return {"playing": True, "title": "B", "artist": "Y", "position_ms": 500}

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "playback": playback, **kwargs})
        req = {"action": "start", "spotify_track_id": "A", "duration_ms": 200000, "scope": "full"}
        return {"ok": True, "waveform_record_requested": req}

    task = asyncio.ensure_future(
        heartbeat_loop(FakeConfig(), Ctrl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap, latency_probe=probe)
    )
    try:
        for _ in range(20000):
            if len(sends) >= 4:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    # re-measured in the last 5 s of song A (200000 - 196000 = 4000 <= 5000), once per play
    assert (196000, 200000) in probe.remeasure_calls
    assert sum(1 for p, d in probe.remeasure_calls if d == 200000 and d - p <= 5000) == 1
    # at the track change the drain used the MEASURED latency (2100 ms), not the
    # config-corrected effective one (500 ms), and ran before invalidate_anchor
    assert cap.drain_latency_ms == pytest.approx(2100.0)
    assert cap.order[:2] == ["drain_tail", "take_pending_as_prev"] or cap.order[0] == "drain_tail"
    assert "invalidate_anchor" in cap.order and cap.order.index("drain_tail") < cap.order.index("invalidate_anchor")


# --- D-611 (P5): waveform_auto_latency - auto-apply of the measured loopback latency ---


def test_d611_config_auto_latency_toml_and_invalid(monkeypatch, tmp_path):
    from daemon.config import DaemonConfig

    _write_toml(monkeypatch, tmp_path)
    assert DaemonConfig.from_toml().waveform_auto_latency is True  # default
    _write_toml(monkeypatch, tmp_path, "waveform_auto_latency = false\n")
    assert DaemonConfig.from_toml().waveform_auto_latency is False
    _write_toml(monkeypatch, tmp_path, "waveform_auto_latency = true\n")
    assert DaemonConfig.from_toml().waveform_auto_latency is True
    _write_toml(monkeypatch, tmp_path, "waveform_auto_latency = 'bogus'\n")
    assert DaemonConfig.from_toml().waveform_auto_latency is True  # invalid -> default true


class _D611Capture(_D610Capture):
    pass


async def _d611_drive(clock, sends, cfg, cap, probe, max_beats=3):
    from daemon.heartbeat import heartbeat_loop

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append({"t": clock.t, "include_heavy": include_heavy})
        return {"ok": True}

    task = asyncio.ensure_future(
        heartbeat_loop(cfg, ScriptedControl(clock), _D538Devices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, capture=cap, latency_probe=probe)
    )
    try:
        for _ in range(20000):
            if len(sends) >= max_beats:
                break
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


async def test_d611_auto_latency_default_uses_measured(caplog):
    # D-611: waveform_auto_latency default true - the measured latency REPLACES the
    # correction completely (no provider estimate, no surcharge added)
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.waveform_latency_compensation_ms = 1000.0
    cap = _D611Capture()
    probe = _D610Probe(start_ms=1900.0)
    sends = []
    with caplog.at_level(logging.INFO):
        await _d611_drive(clock, sends, cfg, cap, probe, max_beats=2)
    assert cap.latency_ms == pytest.approx(1900.0)  # measured only, not 341.33+1000
    start_logs = [r for r in caplog.records if "waveform output latency" in r.message and "mode=auto" in r.message]
    assert start_logs, [r.message for r in caplog.records]
    assert "source=measured(active)" in start_logs[0].message and "effective_ms=1900.00" in start_logs[0].message


async def test_d611_auto_latency_false_uses_legacy(caplog):
    # D-611: waveform_auto_latency false -> legacy behavior: effective = provider
    # estimate + waveform_latency_compensation_ms, the measured value is ignored
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.waveform_latency_compensation_ms = 1000.0
    cfg.waveform_auto_latency = False
    cap = _D611Capture()
    probe = _D610Probe(start_ms=1900.0)
    sends = []
    with caplog.at_level(logging.INFO):
        await _d611_drive(clock, sends, cfg, cap, probe, max_beats=2)
    assert cap.latency_ms == pytest.approx(341.33 + 1000.0)
    start_logs = [r for r in caplog.records if "waveform output latency" in r.message and "mode=legacy" in r.message]
    assert start_logs and "source=node.max-latency" in start_logs[0].message and "surcharge_ms=1000.00" in start_logs[0].message


async def test_d611_auto_without_measurement_falls_back_to_legacy(caplog):
    # D-611: auto mode but the probe could not measure (None) -> legacy fallback
    clock = FakeClock()
    cfg = FakeConfig()
    cfg.waveform_latency_compensation_ms = 100.0
    cap = _D611Capture()
    probe = _D610Probe(start_ms=None)
    sends = []
    with caplog.at_level(logging.INFO):
        await _d611_drive(clock, sends, cfg, cap, probe, max_beats=2)
    assert cap.latency_ms == pytest.approx(341.33 + 100.0)
    assert any("mode=legacy" in r.message for r in caplog.records)


def test_b3_get_state_command_returns_state_immediately(listener_client):
    """B3: get_state is a whitelisted read-only command that answers with
    control.get_state() directly (no beat interval, nothing is set)."""
    client, config = listener_client
    control = FakeControl()
    app = create_listener(config, control, FakeDevices())
    c = TestClient(app)
    r = c.post("/command", json={"command": "get_state", "args": {}}, headers={"X-Device-Token": config.device_token})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["state"] == {"playing": True, "title": "Song", "artist": "Artist"}
    assert control.calls == []  # read-only: no control mutation
