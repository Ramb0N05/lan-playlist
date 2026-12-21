"""Plugin host tests (PLG-ANF-001..008): manifest validation, ed25519 signature,
loader lifecycle, command registry, upload endpoint, heartbeat plugin_status, config keys.
No real HTTP, no real Spotify; all platform interactions mocked."""

import asyncio
import json
import os
import sys
import zipfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from daemon.config import DaemonConfig  # noqa: E402
from daemon.heartbeat import build_payload  # noqa: E402
from daemon.listener import ALLOWED_COMMANDS, create_listener  # noqa: E402
from daemon.plugin_host import (  # noqa: E402
    PluginError,
    PluginHost,
    parse_manifest,
    sign_zip,
    verify_signature,
)


def _manifest(pid="demo-plugin", version="1.0.0", kind="python", targets='["daemon"]', plugin_extra="", tail_extra=""):
    return (
        "[plugin]\n"
        f'id = "{pid}"\n'
        f'name = "Demo Plugin"\n'
        f'version = "{version}"\n'
        f'kind = "{kind}"\n'
        f"targets = {targets}\n"
        f"{plugin_extra}"
        "\n[[modules]]\n"
        'target = "daemon"\n'
        'entry = "plugin.py"\n'
        'hooks = ["demo.hook", "listener.command"]\n'
        f"{tail_extra}"
    )


ENTRY_CODE = (
    "def register(registry):\n"
    '    registry.register("demo.hook", "demo-plugin", lambda: "ok")\n'
    "\n"
    "commands = {'demo_cmd': lambda args: {'ok': True, 'echo': args}}\n"
)


def make_zip(path, manifest=None, entry=ENTRY_CODE, sign_key=None):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("plugin.toml", manifest or _manifest())
        zf.writestr("plugin.py", entry)
    if sign_key is not None:
        sign_zip(path, sign_key)
    return path


def make_key():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return Ed25519PrivateKey.generate()


class FakeConfig:
    app_url = "http://app.test"
    device_token = "test-token"
    spotify_executable_path = "/usr/bin/spotify"
    restart_on_exit = True
    listener_port = 9753
    heartbeat_interval_sec = 1.0


class FakeControl:
    def get_state(self):
        return {"playing": False, "title": "", "artist": ""}


class FakeDevices:
    def list_devices(self):
        return []


# --- PLG-ANF-001: manifest validation -------------------------------------


def test_manifest_valid():
    spec = parse_manifest(_manifest(plugin_extra="restart_required = true\n", tail_extra='\n[ui]\nflag = "zaag"\n'))
    assert spec.id == "demo-plugin"
    assert spec.version == "1.0.0"
    assert spec.kind == "python"
    assert spec.targets == ["daemon"]
    assert spec.restart_required is True
    assert spec.modules[0].hooks == ["demo.hook", "listener.command"]
    assert spec.ui == {"flag": "zaag"}


@pytest.mark.parametrize(
    "manifest",
    [
        "[plugin]\nname = 'x'\nversion = '1.0.0'\nkind = 'python'\n targets = ['daemon']\n",  # missing id
        _manifest(pid="Bad_ID"),  # not kebab-case
        _manifest(version="1.0"),  # not semver
        _manifest(kind="binary"),  # unknown kind
        _manifest(targets='["mainframe"]'),  # unknown target
        _manifest().replace('hooks = ["demo.hook", "listener.command"]', "hooks = [1]"),  # bad hook type
        "not toml at all {{{",
    ],
)
def test_manifest_invalid(manifest):
    with pytest.raises(PluginError) as exc:
        parse_manifest(manifest)
    assert exc.value.code == "invalid_manifest"


# --- PLG-ANF-007: signature --------------------------------------------------


def test_signature_positive_and_negative(tmp_path):
    key = make_key()
    pub_hex = key.public_key().public_bytes_raw().hex()
    zip_path = make_zip(tmp_path / "p.zip", sign_key=key)
    assert verify_signature(zip_path, pub_hex) is True
    # tampered content -> invalid
    with zipfile.ZipFile(zip_path, "a") as zf:
        zf.writestr("extra.txt", "tampered")
    assert verify_signature(zip_path, pub_hex) is False
    # unsigned zip -> invalid when a pubkey is configured
    zip2 = make_zip(tmp_path / "p2.zip")
    assert verify_signature(zip2, pub_hex) is False
    # invalid pubkey -> defined error
    with pytest.raises(PluginError):
        verify_signature(zip_path, "zz-not-hex")


def test_load_rejects_unsigned_when_pubkey_set(tmp_path):
    key = make_key()
    pub_hex = key.public_key().public_bytes_raw().hex()
    host = PluginHost(tmp_path / "plugins", allow_unsigned=False, signing_pubkey=pub_hex)
    tmp_path.joinpath("incoming").mkdir(parents=True, exist_ok=True)
    zip_path = make_zip(tmp_path / "incoming" / "demo-plugin-1.0.0.zip")  # unsigned
    with pytest.raises(PluginError) as exc:
        host.load_zip(zip_path)
    assert exc.value.code == "bad_signature"
    # signed loads fine
    signed = make_zip(tmp_path / "signed.zip", sign_key=key)
    spec = host.load_zip(signed)
    assert spec.id == "demo-plugin"
    assert host.plugins["demo-plugin"]["signed"] is True


def test_load_allows_unsigned_without_pubkey(tmp_path):
    host = PluginHost(tmp_path / "plugins", allow_unsigned=True, signing_pubkey=None)
    zip_path = make_zip(tmp_path / "p.zip")
    spec = host.load_zip(zip_path)
    assert spec.id == "demo-plugin"
    assert host.plugins["demo-plugin"]["signed"] is False


# --- PLG-ANF-005: lifecycle ---------------------------------------------------


def _write_installed(root, pid="demo-plugin", version="1.0.0"):
    pkg = root / "plugins" / "installed" / f"{pid}-{version}"
    pkg.mkdir(parents=True)
    (pkg / "plugin.toml").write_text(_manifest(pid=pid, version=version))
    (pkg / "plugin.py").write_text(ENTRY_CODE)
    return pkg


def test_scan_loads_installed_dir_and_hooks_registered(tmp_path):
    _write_installed(tmp_path)
    host = PluginHost(tmp_path / "plugins")
    loaded = host.scan()
    assert loaded == ["demo-plugin-1.0.0"]
    assert host.registry.handlers("demo.hook") != []
    assert "demo_cmd" in host.commands
    status = {p["id"]: p for p in host.status()}
    assert status["demo-plugin"]["enabled"] is True
    assert status["demo-plugin"]["loaded"] is True


def test_control_enable_disable_uninstall(tmp_path):
    _write_installed(tmp_path)
    host = PluginHost(tmp_path / "plugins")
    host.scan()
    # disable -> hooks deregistered, modules removed, state persisted
    res = host.control("disable", "demo-plugin")
    assert res["ok"] is True and res["plugin"]["enabled"] is False
    assert host.registry.handlers("demo.hook") == []
    assert "demo_cmd" not in host.commands
    state = json.loads((tmp_path / "plugins" / "state.json").read_text())
    assert state["plugins"]["demo-plugin"]["enabled"] is False
    # enable -> hooks re-registered
    res = host.control("enable", "demo-plugin")
    assert res["ok"] is True and res["plugin"]["enabled"] is True
    assert host.registry.handlers("demo.hook") != []
    # uninstall -> installed dir + state gone
    res = host.control("uninstall", "demo-plugin")
    assert res["ok"] is True
    assert not (tmp_path / "plugins" / "installed" / "demo-plugin-1.0.0").exists()
    state = json.loads((tmp_path / "plugins" / "state.json").read_text())
    assert "demo-plugin" not in state["plugins"]


def test_control_list_and_unknown_plugin(tmp_path):
    host = PluginHost(tmp_path / "plugins")
    res = host.control("list")
    assert res["ok"] is True and res["plugins"] == []
    with pytest.raises(PluginError):
        host.control("enable", "nope")


def test_pin_version_blocks_other_versions(tmp_path):
    _write_installed(tmp_path, version="1.0.0")
    host = PluginHost(tmp_path / "plugins")
    host.scan()
    host._plugin_state("demo-plugin")["pin_version"] = "1.0.0"
    host._save_state()
    other = _write_installed(tmp_path, version="2.0.0")
    with pytest.raises(PluginError) as exc:
        host.load_dir(other)
    assert exc.value.code == "pin_mismatch"


def test_disabled_in_state_stays_inactive_after_scan(tmp_path):
    _write_installed(tmp_path)
    host = PluginHost(tmp_path / "plugins")
    host._plugin_state("demo-plugin")["enabled"] = False
    host._save_state()
    host.scan()
    assert host.registry.handlers("demo.hook") == []
    assert host.plugins["demo-plugin"]["enabled"] is False


# --- PLG-ANF-003/008: listener command registry + upload endpoint ------------


def _host_with_plugin(tmp_path):
    _write_installed(tmp_path)
    host = PluginHost(tmp_path / "plugins")
    host.scan()
    return host


def test_plugin_control_command_and_plugin_command_dispatch(tmp_path):
    host = _host_with_plugin(tmp_path)
    app = create_listener(FakeConfig(), FakeControl(), FakeDevices(), plugin_host=host)
    client = TestClient(app)
    headers = {"X-Device-Token": "test-token"}
    assert "plugin_control" in ALLOWED_COMMANDS
    r = client.post("/command", json={"command": "plugin_control", "args": {"action": "list"}}, headers=headers)
    assert r.json()["ok"] is True
    assert r.json()["plugins"][0]["id"] == "demo-plugin"
    # plugin-registered command dispatches through the registry
    r = client.post("/command", json={"command": "demo_cmd", "args": {"x": 1}}, headers=headers)
    assert r.json()["ok"] is True and r.json()["echo"] == {"x": 1}
    r = client.post("/command", json={"command": "plugin_control", "args": {"action": "disable", "plugin_id": "demo-plugin"}}, headers=headers)
    assert r.json()["ok"] is True and r.json()["plugin"]["enabled"] is False
    # after disable the plugin command is deregistered
    r = client.post("/command", json={"command": "demo_cmd", "args": {"x": 1}}, headers=headers)
    assert r.json()["error"]["code"] == "unknown_command"
    # unknown command still rejected
    r = client.post("/command", json={"command": "bogus"}, headers=headers)
    assert r.json()["error"]["code"] == "unknown_command"
    # without token still 401
    r = client.post("/command", json={"command": "plugin_control", "args": {"action": "list"}})
    assert r.status_code == 401


def test_plugins_upload_endpoint(tmp_path):
    host = PluginHost(tmp_path / "plugins")
    app = create_listener(FakeConfig(), FakeControl(), FakeDevices(), plugin_host=host)
    client = TestClient(app)
    headers = {"X-Device-Token": "test-token"}
    zip_path = make_zip(tmp_path / "demo-plugin-1.0.0.zip")
    with zip_path.open("rb") as fh:
        r = client.post("/plugins/upload", files={"file": ("demo-plugin-1.0.0.zip", fh, "application/zip")}, headers=headers)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["plugin"]["id"] == "demo-plugin"
    assert (tmp_path / "plugins" / "incoming" / "demo-plugin-1.0.0.zip").exists()
    assert (tmp_path / "plugins" / "installed" / "demo-plugin-1.0.0" / "plugin.toml").exists()
    # non-zip rejected
    r = client.post("/plugins/upload", files={"file": ("x.txt", b"nope", "text/plain")}, headers=headers)
    assert r.json()["ok"] is False and r.json()["error"]["code"] == "invalid_package"
    # wrong token -> 401
    r = client.post("/plugins/upload", files={"file": ("demo.zip", b"PK\x03\x04", "application/zip")}, headers={"X-Device-Token": "wrong"})
    assert r.status_code == 401


def test_plugins_upload_rejected_when_host_disabled(tmp_path):
    host = PluginHost(tmp_path / "plugins", enabled=False)
    app = create_listener(FakeConfig(), FakeControl(), FakeDevices(), plugin_host=host)
    client = TestClient(app)
    zip_path = make_zip(tmp_path / "demo.zip")
    with zip_path.open("rb") as fh:
        r = client.post("/plugins/upload", files={"file": ("demo.zip", fh, "application/zip")}, headers={"X-Device-Token": "test-token"})
    assert r.json()["ok"] is False and r.json()["error"]["code"] == "plugins_disabled"


# --- PLG-ANF-008: heartbeat plugin_status ------------------------------------


def test_build_payload_carries_plugin_status():
    payload = build_payload(
        FakeConfig(), FakeControl(), FakeDevices(), "running", False,
        playback={"playing": False}, plugin_status=[{"id": "demo-plugin", "enabled": True}],
    )
    assert payload["plugin_status"] == [{"id": "demo-plugin", "enabled": True}]
    # absent without plugin host (downward compatible)
    payload = build_payload(FakeConfig(), FakeControl(), FakeDevices(), "running", False, playback={"playing": False})
    assert "plugin_status" not in payload


def test_heartbeat_loop_sends_plugin_status(tmp_path):
    from daemon.heartbeat import heartbeat_loop

    host = _host_with_plugin(tmp_path)
    sends = []

    class Clock:
        t = 1000.0

        def monotonic(self):
            return self.t

        async def sleep(self, seconds):
            self.t += seconds
            await asyncio.sleep(0)

    clock = Clock()

    async def fake_send(config, ctrl, dev, status, include_heavy=False, playback=None, **kwargs):
        sends.append(kwargs)
        return {"ok": True}

    async def run():
        task = asyncio.ensure_future(
            heartbeat_loop(FakeConfig(), FakeControl(), FakeDevices(), lambda: "running", send=fake_send, sleep=clock.sleep, monotonic=clock.monotonic, plugin_host=host)
        )
        for _ in range(10000):
            if sends:
                break
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert sends and sends[0]["plugin_status"][0]["id"] == "demo-plugin"


# --- PLG-ANF-006: config keys --------------------------------------------------


def _toml_cwd(monkeypatch, tmp_path, body: str):
    """D-621: write ./lan-playlist-daemon.toml into an isolated cwd (HOME redirected)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "lan-playlist-daemon.toml").write_text(body)


def test_config_plugin_keys_env_ignored(monkeypatch, tmp_path):
    """D-621/ENV-1: DAEMON_* env vars are ignored; plugin keys come from the TOML."""
    monkeypatch.setenv("DAEMON_PLUGINS_DIR", str(tmp_path / "env-plugs"))
    monkeypatch.setenv("DAEMON_PLUGINS_ENABLED", "false")
    monkeypatch.setenv("DAEMON_ALLOW_UNSIGNED", "false")
    monkeypatch.setenv("DAEMON_SIGNING_PUBKEY", "ab" * 32)
    _toml_cwd(
        monkeypatch,
        tmp_path,
        'app_url = "http://app.test"\n'
        'device_token = "tok"\n'
        f'plugins_dir = "{tmp_path}/plugs"\n'
        "plugins_enabled = false\n",
    )
    cfg = DaemonConfig.from_toml()
    assert cfg.plugins_dir == f"{tmp_path}/plugs"  # TOML wins over DAEMON_PLUGINS_DIR
    assert cfg.plugins_enabled is False
    assert cfg.signing_pubkey is None  # env pubkey ignored
    assert cfg.allow_unsigned is True  # no pubkey in TOML -> unsigned allowed (DEC-4)


def test_config_allow_unsigned_default_derives_from_pubkey(monkeypatch, tmp_path):
    key = make_key()
    pub_hex = key.public_key().public_bytes_raw().hex()
    _toml_cwd(
        monkeypatch,
        tmp_path,
        'app_url = "http://app.test"\n'
        'device_token = "tok"\n'
        f'signing_pubkey = "{pub_hex}"\n',
    )
    cfg = DaemonConfig.from_toml()
    assert cfg.signing_pubkey == pub_hex
    assert cfg.allow_unsigned is False  # pubkey set -> unsigned rejected by default
    _toml_cwd(
        monkeypatch,
        tmp_path,
        'app_url = "http://app.test"\n'
        'device_token = "tok"\n'
        f'signing_pubkey = "{pub_hex}"\n'
        "allow_unsigned = true\n",
    )
    cfg = DaemonConfig.from_toml()
    assert cfg.allow_unsigned is True


def test_config_plugin_keys_from_toml(monkeypatch, tmp_path):
    _toml_cwd(
        monkeypatch,
        tmp_path,
        'app_url = "http://app.test"\n'
        'device_token = "tok"\n'
        'plugins_dir = "/tmp/plugs"\n'
        "plugins_enabled = true\n"
        "allow_unsigned = true\n"
        'signing_pubkey = "' + "ab" * 32 + '"\n',
    )
    cfg = DaemonConfig.from_toml()
    assert cfg.plugins_dir == "/tmp/plugs"
    assert cfg.plugins_enabled is True
    assert cfg.allow_unsigned is True
    assert cfg.signing_pubkey == "ab" * 32


# --- PLG-ANF-013: per-plugin config action + analysis config bridge ----------


def test_plg_anf_013_control_config_action_stores_state(tmp_path):
    host = PluginHost(tmp_path / "plugins")
    host.scan()
    res = host.control("config", "feature-detector-zaag", config={"ZAAG_PULSE_MIN": 0.5})
    assert res["ok"] is True
    assert res["config"] == {"ZAAG_PULSE_MIN": 0.5}
    state = json.loads((tmp_path / "plugins" / "state.json").read_text(encoding="utf-8"))
    assert state["plugins"]["feature-detector-zaag"]["config"] == {"ZAAG_PULSE_MIN": 0.5}


def test_plg_anf_013_control_config_rejects_non_dict(tmp_path):
    host = PluginHost(tmp_path / "plugins")
    with pytest.raises(PluginError):
        host.control("config", "feature-detector-zaag", config=["not-a-dict"])


def test_plg_anf_013_plugin_config_merges_builtin_manifest_and_state(tmp_path):
    host = PluginHost(tmp_path / "plugins")
    cfg = host.plugin_config("feature-detector-microwave")
    assert cfg["MICROWAVE_WOBBLE_MIN"] == 20.0
    assert cfg["MICROWAVE_PEAK_MIN"] == 8.0
    host.control("config", "feature-detector-microwave", config={"MICROWAVE_WOBBLE_MIN": 30.0})
    cfg = host.plugin_config("feature-detector-microwave")
    assert cfg["MICROWAVE_WOBBLE_MIN"] == 30.0  # state.json override wins
    assert cfg["MICROWAVE_PEAK_MIN"] == 8.0  # untouched default stays


def test_plg_anf_013_builtin_enabled_reflects_state(tmp_path):
    host = PluginHost(tmp_path / "plugins")
    assert host.builtin_enabled("feature-detector-microwave") is True
    host.control("disable", "feature-detector-microwave")
    assert host.builtin_enabled("feature-detector-microwave") is False
    host.control("enable", "feature-detector-microwave")
    assert host.builtin_enabled("feature-detector-microwave") is True
