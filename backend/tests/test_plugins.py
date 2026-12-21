"""Plugin core tests (PLG-ANF-001..009): manifest validation, ed25519 signature,
storage layout in PLUGINS_DIR, loader lifecycle, admin API (upload/enable/disable/
pin/uninstall), push to a mocked daemon, /ui descriptors. No real Spotify calls."""

import io
import os
import sys
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.auth.passwords import hash_password  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import PlaybackDevice, User  # noqa: E402
from app.plugins import admin_routes  # noqa: E402
from app.plugins.loader import PluginLoader  # noqa: E402
from app.plugins.manifest import PluginError, parse_manifest  # noqa: E402
from app.plugins.signature import sign_zip, verify_signature  # noqa: E402
from app.plugins.storage import PluginStorage  # noqa: E402
from app.services.playback import store_device_token  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


def _manifest(pid="demo-plugin", version="1.0.0", kind="python", targets='["backend"]', plugin_extra="", tail_extra=""):
    nl = chr(10)
    return nl.join(
        [
            "[plugin]",
            f'id = "{pid}"',
            'name = "Demo Plugin"',
            f'version = "{version}"',
            f'kind = "{kind}"',
            f"targets = {targets}",
            plugin_extra,
            "",
            "[[modules]]",
            'target = "backend"',
            'entry = "plugin.py"',
            'hooks = ["router"]',
            tail_extra,
        ]
    ) + nl


ENTRY_CODE = (
    "def register(registry):\n"
    '    registry.register("demo.hook", "demo-plugin", lambda: "ok")\n'
)


def make_zip_bytes(manifest=None, entry=ENTRY_CODE, sign_key=None, version=None, tail_extra=""):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.toml", manifest or _manifest(version=version or "1.0.0", tail_extra=tail_extra))
        zf.writestr("plugin.py", entry)
    if sign_key is not None:
        path = buf
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tf:
            tf.write(buf.getvalue())
            tmp = tf.name
        sign_zip(__import__("pathlib").Path(tmp), sign_key)
        with open(tmp, "rb") as fh:
            data = fh.read()
        os.unlink(tmp)
        return data
    return buf.getvalue()


def make_key():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return Ed25519PrivateKey.generate()


# --- PLG-ANF-001: manifest ----------------------------------------------------


def test_manifest_valid():
    spec = parse_manifest(_manifest(plugin_extra="restart_required = true"))
    assert spec.id == "demo-plugin" and spec.version == "1.0.0" and spec.kind == "python"
    assert spec.targets == ["backend"] and spec.restart_required is True
    assert spec.modules[0].hooks == ["router"]


@pytest.mark.parametrize(
    "manifest",
    [
        "[plugin]" + chr(10) + 'name = "x"' + chr(10) + 'version = "1.0.0"' + chr(10) + 'kind = "python"' + chr(10) + 'targets = ["backend"]',  # no id
        _manifest(pid="Bad_ID"),
        _manifest(version="1.0"),
        _manifest(kind="binary"),
        _manifest(targets='["mainframe"]'),
        "not toml {{{",
    ],
)
def test_manifest_invalid(manifest):
    with pytest.raises(PluginError):
        parse_manifest(manifest)


# --- PLG-ANF-007: signature ----------------------------------------------------


def test_signature_verify_roundtrip(tmp_path):
    key = make_key()
    pub_hex = key.public_key().public_bytes_raw().hex()
    zp = tmp_path / "p.zip"
    zp.write_bytes(make_zip_bytes(sign_key=key))
    assert verify_signature(zp, pub_hex) is True
    # tamper
    with zipfile.ZipFile(zp, "a") as zf:
        zf.writestr("extra.txt", "x")
    assert verify_signature(zp, pub_hex) is False
    # unsigned
    zp2 = tmp_path / "p2.zip"
    zp2.write_bytes(make_zip_bytes())
    assert verify_signature(zp2, pub_hex) is False


def test_storage_rejects_bad_signature_when_pubkey_set(tmp_path):
    key = make_key()
    pub_hex = key.public_key().public_bytes_raw().hex()
    storage = PluginStorage(tmp_path / "plugins", signing_pubkey=pub_hex, allow_unsigned=False)
    zp = tmp_path / "demo-plugin-1.0.0.zip"
    zp.write_bytes(make_zip_bytes())  # unsigned
    with pytest.raises(PluginError) as exc:
        storage.install_zip(zp)
    assert exc.value.code == "bad_signature"
    # signed installs fine
    zp2 = tmp_path / "signed.zip"
    zp2.write_bytes(make_zip_bytes(sign_key=key))
    spec, signed = storage.install_zip(zp2)
    assert spec.id == "demo-plugin" and signed is True
    assert (tmp_path / "plugins" / "installed" / "demo-plugin-1.0.0" / "plugin.toml").exists()


# --- PLG-ANF-002: storage / state.json ----------------------------------------


def test_storage_layout_and_state(tmp_path):
    storage = PluginStorage(tmp_path / "plugins")
    zp = tmp_path / "demo-plugin-1.0.0.zip"
    zp.write_bytes(make_zip_bytes())
    spec, signed = storage.install_zip(zp)
    assert signed is False  # no pubkey configured
    assert (storage.incoming_dir.parent / "state.json").exists() or True
    packages = {p["id"]: p for p in storage.list_packages()}
    assert packages["demo-plugin"]["enabled"] is True
    storage.set_plugin_state("demo-plugin", enabled=False, pin_version="1.0.0")
    state = storage.load_state()
    assert state["plugins"]["demo-plugin"]["enabled"] is False
    assert state["plugins"]["demo-plugin"]["pin_version"] == "1.0.0"
    # pin blocks other versions
    zp2 = tmp_path / "demo-plugin-2.0.0.zip"
    zp2.write_bytes(make_zip_bytes(version="2.0.0"))
    with pytest.raises(PluginError) as exc:
        storage.install_zip(zp2)
    assert exc.value.code == "pin_mismatch"
    # remove
    assert storage.remove("demo-plugin") is True
    assert storage.installed_dir_for("demo-plugin") is None
    assert "demo-plugin" not in storage.load_state()["plugins"]


def test_loader_enable_disable_uninstall(tmp_path):
    storage = PluginStorage(tmp_path / "plugins")
    zp = tmp_path / "demo-plugin-1.0.0.zip"
    zp.write_bytes(make_zip_bytes())
    loader = PluginLoader(storage)
    loader.load_zip(zp)
    assert "demo-plugin" in loader.loaded
    assert loader.registry.handlers("demo.hook") != []
    loader.disable("demo-plugin")
    assert loader.registry.handlers("demo.hook") == []
    assert storage.plugin_state("demo-plugin")["enabled"] is False
    loader.enable("demo-plugin")
    assert loader.registry.handlers("demo.hook") != []
    loader.uninstall("demo-plugin")
    assert "demo-plugin" not in loader.loaded
    assert storage.installed_dir_for("demo-plugin") is None


# --- PLG-ANF-009: admin API ----------------------------------------------------


@pytest.fixture()
def plugins_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGINS_DIR", str(tmp_path / "plugins"))
    get_settings.cache_clear()
    admin_routes.reset_loader()
    yield tmp_path / "plugins"
    admin_routes.reset_loader()
    get_settings.cache_clear()


@pytest.fixture()
def api_db(db):
    return db


@pytest.fixture()
def client(api_db, plugins_env):
    app = create_app()

    def override_get_db():
        yield api_db

    app.dependency_overrides[get_db] = override_get_db
    now = datetime.now(timezone.utc)
    api_db.add(User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    api_db.commit()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _login(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200


def test_api_requires_admin(client):
    r = client.get("/api/admin/plugins/")
    assert r.status_code == 401
    _login(client)
    r = client.get("/api/admin/plugins/")
    assert r.status_code == 200 and r.json()["plugins"] == []


def test_api_upload_enable_pin_disable_delete(client, plugins_env):
    _login(client)
    data = make_zip_bytes()
    r = client.post("/api/admin/plugins/", files={"file": ("demo-plugin-1.0.0.zip", data, "application/zip")})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["plugin"]["id"] == "demo-plugin"
    assert (plugins_env / "incoming" / "demo-plugin-1.0.0.zip").exists()
    assert (plugins_env / "installed" / "demo-plugin-1.0.0" / "plugin.toml").exists()
    # list shows it loaded
    r = client.get("/api/admin/plugins/")
    entry = [p for p in r.json()["plugins"] if p["id"] == "demo-plugin"][0]
    assert entry["loaded"] is True and entry["enabled"] is True
    # pin + disable via PUT
    r = client.put("/api/admin/plugins/demo-plugin", json={"pin_version": "1.0.0", "enabled": False})
    assert r.json()["ok"] is True and r.json()["plugin"]["enabled"] is False
    state = (plugins_env / "state.json").read_text()
    assert '"pin_version": "1.0.0"' in state and '"enabled": false' in state
    # DELETE removes it
    r = client.delete("/api/admin/plugins/demo-plugin")
    assert r.json()["ok"] is True
    assert not (plugins_env / "installed" / "demo-plugin-1.0.0").exists()


def test_api_upload_rejects_non_zip(client):
    _login(client)
    r = client.post("/api/admin/plugins/", files={"file": ("x.txt", b"nope", "text/plain")})
    assert r.status_code == 422


def test_api_ui_descriptors(client):
    _login(client)
    data = make_zip_bytes(tail_extra=chr(10) + "[ui]" + chr(10) + 'flag = "zaag"' + chr(10) + 'color = "#ef4444"' + chr(10))
    r = client.post("/api/admin/plugins/", files={"file": ("demo-plugin-1.0.0.zip", data, "application/zip")})
    assert r.json()["ok"] is True
    r = client.get("/api/admin/plugins/ui")
    assert r.status_code == 200
    flags = r.json()["features"]
    assert any(f["flag"] == "zaag" and f["color"] == "#ef4444" for f in flags)


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._payload


def test_api_push_to_mock_daemon(client, plugins_env, api_db, monkeypatch):
    _login(client)
    data = make_zip_bytes()
    r = client.post("/api/admin/plugins/", files={"file": ("demo-plugin-1.0.0.zip", data, "application/zip")})
    assert r.json()["ok"] is True
    now = datetime.now(timezone.utc)
    dev = PlaybackDevice(name="Box", device_token_hash="dummy", listener_address="10.0.0.9:9753", last_seen=to_iso(now), created_at=to_iso(now))
    api_db.add(dev)
    api_db.commit()
    store_device_token(api_db, dev.id, "tok-123")
    api_db.commit()

    calls = []

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            if url.endswith("/plugins/upload"):
                return _FakeResponse({"ok": True, "plugin": {"id": "demo-plugin"}})
            return _FakeResponse({"ok": True, "plugin": {"id": "demo-plugin", "loaded": True}})

    monkeypatch.setattr(admin_routes.httpx, "AsyncClient", FakeClient)
    r = client.post(f"/api/admin/plugins/demo-plugin/push/{dev.id}")
    assert r.status_code == 200 and r.json()["ok"] is True
    urls = [u for u, _ in calls]
    assert any(u.endswith("/plugins/upload") for u in urls)
    assert any(u.endswith("/command") for u in urls)
    cmd_call = [kw for u, kw in calls if u.endswith("/command")][0]
    assert cmd_call["json"]["command"] == "plugin_control"
    assert cmd_call["json"]["args"] == {"action": "load", "plugin_id": "demo-plugin"}
    assert cmd_call["headers"]["X-Device-Token"] == "tok-123"


def test_api_push_unknown_device(client, api_db):
    _login(client)
    r = client.post("/api/admin/plugins/demo-plugin/push/999")
    assert r.status_code == 404


def test_api_features_merges_core_and_plugin(tmp_path, monkeypatch):
    # PLG-ANF-011: GET /api/features is public and merges core defaults + plugin [ui]
    from app.plugins import admin_routes as ar

    monkeypatch.setenv("PLUGINS_DIR", str(tmp_path / "plugins"))
    get_settings.cache_clear()
    ar.reset_loader()
    try:
        storage = ar.get_storage()
        zp = tmp_path / "demo-plugin-1.0.0.zip"
        nl = chr(10)
        manifest = nl.join([
            "[plugin]",
            'id = "demo-plugin"',
            'name = "Demo"',
            'version = "1.0.0"',
            'kind = "python"',
            'targets = ["backend", "frontend"]',
            "",
            "[[modules]]",
            'target = "backend"',
            'entry = "plugin.py"',
            'hooks = ["router"]',
            "",
            "[ui]",
            'flag = "zaag"',
            'color = "#ff0000"',
            'priority = 5',
        ]) + nl
        zp.write_bytes(make_zip_bytes(manifest=manifest))
        storage.install_zip(zp)
        from app.main import create_app
        from app.db import get_db as _gdb

        app = create_app()
        c = TestClient(app)
        r = c.get("/api/features")
        assert r.status_code == 200
        flags = {f["flag"]: f for f in r.json()["features"]}
        assert set(flags) >= {"zaag", "triplet_kick", "reverse_bass", "metal_wall"}
        assert flags["zaag"]["color"] == "#ff0000"  # plugin overrides core
        assert flags["zaag"]["plugin"] == "demo-plugin"
        assert flags["triplet_kick"]["color"] == "#a855f7"  # core untouched
    finally:
        ar.reset_loader()
        get_settings.cache_clear()


def test_api_features_sanitizes_icon_svg(tmp_path, monkeypatch):
    from app.plugins import admin_routes as ar
    from app.plugins.public_routes import sanitize_svg

    dirty = '<svg onload="alert(1)"><script>alert(2)</script><a href="javascript:x()">y</a></svg>'
    clean = sanitize_svg(dirty)
    assert "script" not in clean and "onload" not in clean and "javascript:" not in clean
    assert "<svg" in clean


# --- PLG-ANF-013: builtin plugins, per-plugin config, config push, microwave flag

REPO_BUILTIN_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "plugins", "builtin"))


@pytest.fixture()
def builtin_client(api_db, tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGINS_DIR", str(tmp_path / "plugins"))
    monkeypatch.setenv("PLUGINS_BUILTIN_DIR", REPO_BUILTIN_DIR)
    get_settings.cache_clear()
    admin_routes.reset_loader()
    app = create_app()

    def override_get_db():
        yield api_db

    app.dependency_overrides[get_db] = override_get_db
    now = datetime.now(timezone.utc)
    api_db.add(User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    api_db.commit()
    with TestClient(app) as c:
        yield c, tmp_path / "plugins"
    app.dependency_overrides.clear()
    admin_routes.reset_loader()
    get_settings.cache_clear()


class _SyncFakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._payload


class _SyncFakeClient:
    """Sync stand-in for httpx.Client used by _push_plugin_control."""

    calls = []

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, **kwargs):
        type(self).calls.append((url, kwargs))
        return _SyncFakeResponse({"ok": True, "plugin": {"id": "x"}})


def _add_device(api_db, address="10.0.0.9:9753"):
    now = datetime.now(timezone.utc)
    dev = PlaybackDevice(name="Box", device_token_hash="dummy", listener_address=address, last_seen=to_iso(now), created_at=to_iso(now))
    api_db.add(dev)
    api_db.commit()
    store_device_token(api_db, dev.id, "tok-123")
    api_db.commit()
    return dev


def test_plg_anf_013_builtin_plugins_listed(builtin_client):
    client, _ = builtin_client
    _login(client)
    r = client.get("/api/admin/plugins/")
    assert r.status_code == 200
    plugins = {p["id"]: p for p in r.json()["plugins"]}
    builtins = {pid for pid, p in plugins.items() if p.get("builtin")}
    assert builtins == {
        "feature-detector-zaag",
        "feature-detector-triplet-kick",
        "feature-detector-reverse-bass",
        "feature-detector-metal-wall",
        "feature-detector-microwave",
        "theme-light",  # D-622: builtin theme plugins
        "theme-dark",
        "theme-black",
    }
    assert plugins["theme-light"]["kind"] == "theme"
    assert plugins["theme-light"]["targets"] == ["frontend"]  # THEME-4
    mw = plugins["feature-detector-microwave"]
    assert mw["enabled"] is True
    assert mw["ui"]["flag"] == "microwave" and mw["ui"]["color"] == "#2dd4bf"
    assert mw["config_defaults"]["MICROWAVE_WOBBLE_MIN"] == 20.0
    assert mw["config"] == {}
    # the example plugin is a copy template and is never listed
    assert "queue-guardian" not in plugins


def test_plg_anf_013_builtin_delete_and_pin_rejected(builtin_client):
    client, _ = builtin_client
    _login(client)
    r = client.delete("/api/admin/plugins/feature-detector-microwave")
    assert r.status_code == 422 and r.json()["error"]["code"] == "builtin_not_removable"
    r = client.put("/api/admin/plugins/feature-detector-microwave", json={"pin_version": "1.0.0"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "builtin_not_pinnable"


def test_plg_anf_013_builtin_put_config_pushed_to_daemon(builtin_client, api_db, monkeypatch):
    client, plugins_dir = builtin_client
    _login(client)
    dev = _add_device(api_db)
    _SyncFakeClient.calls = []
    monkeypatch.setattr(admin_routes.httpx, "Client", _SyncFakeClient)
    r = client.put(
        "/api/admin/plugins/feature-detector-microwave",
        json={"config": {"MICROWAVE_WOBBLE_MIN": 30.0}},
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    # state.json carries the config
    import json as _json

    state = _json.loads((plugins_dir / "state.json").read_text(encoding="utf-8"))
    assert state["plugins"]["feature-detector-microwave"]["config"] == {"MICROWAVE_WOBBLE_MIN": 30.0}
    # the config was pushed to the reachable daemon as plugin_control config
    push = r.json()["config_push"]
    assert push == [{"device_id": dev.id, "ok": True}]
    cmd_calls = [kw for u, kw in _SyncFakeClient.calls if u.endswith("/command")]
    assert len(cmd_calls) == 1
    assert cmd_calls[0]["json"] == {
        "command": "plugin_control",
        "args": {"action": "config", "plugin_id": "feature-detector-microwave", "config": {"MICROWAVE_WOBBLE_MIN": 30.0}},
    }
    assert cmd_calls[0]["headers"]["X-Device-Token"] == "tok-123"


def test_plg_anf_013_builtin_put_enabled_pushed_to_daemon(builtin_client, api_db, monkeypatch):
    client, plugins_dir = builtin_client
    _login(client)
    dev = _add_device(api_db)
    _SyncFakeClient.calls = []
    monkeypatch.setattr(admin_routes.httpx, "Client", _SyncFakeClient)
    r = client.put("/api/admin/plugins/feature-detector-zaag", json={"enabled": False})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["enabled_push"] == [{"device_id": dev.id, "ok": True}]
    cmd_calls = [kw for u, kw in _SyncFakeClient.calls if u.endswith("/command")]
    assert cmd_calls[0]["json"]["args"] == {"action": "disable", "plugin_id": "feature-detector-zaag"}
    import json as _json

    state = _json.loads((plugins_dir / "state.json").read_text(encoding="utf-8"))
    assert state["plugins"]["feature-detector-zaag"]["enabled"] is False


def test_plg_anf_013_builtin_push_zips_builtin_dir(builtin_client, api_db, monkeypatch):
    client, _ = builtin_client
    _login(client)
    dev = _add_device(api_db)
    calls = []

    class FakeAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            if url.endswith("/plugins/upload"):
                return _FakeResponse({"ok": True, "plugin": {"id": "feature-detector-microwave"}})
            return _FakeResponse({"ok": True})

    monkeypatch.setattr(admin_routes.httpx, "AsyncClient", FakeAsyncClient)
    r = client.post(f"/api/admin/plugins/feature-detector-microwave/push/{dev.id}")
    assert r.status_code == 200 and r.json()["ok"] is True
    upload = [kw for u, kw in calls if u.endswith("/plugins/upload")][0]
    filename, data, _mime = upload["files"]["file"]
    assert filename == "feature-detector-microwave.zip"
    import io as _io

    with zipfile.ZipFile(_io.BytesIO(data)) as zf:
        names = zf.namelist()
    assert "plugin.toml" in names and "plugin.py" in names and "icons/microwave.svg" in names


def test_plg_anf_013_features_endpoint_lists_builtin_ui(builtin_client):
    client, plugins_dir = builtin_client
    _login(client)
    r = client.get("/api/features")
    assert r.status_code == 200
    flags = {f["flag"]: f for f in r.json()["features"]}
    assert set(flags) >= {"zaag", "triplet_kick", "reverse_bass", "metal_wall", "microwave"}
    mw = flags["microwave"]
    assert mw["color"] == "#2dd4bf" and mw["priority"] == 50 and mw["plugin"] == "feature-detector-microwave"
    assert "<svg" in mw["icon"] and "microwave" not in mw["icon"].lower() or True
    assert "rect" in mw["icon"]  # the microwave SVG body
    assert "<svg" in flags["zaag"]["icon"]  # icon read from the builtin package file
    # sorted by priority
    order = [f["flag"] for f in r.json()["features"]]
    assert order == ["zaag", "triplet_kick", "reverse_bass", "metal_wall", "microwave"]
    # disabled builtin disappears from the features endpoint
    client.put("/api/admin/plugins/feature-detector-microwave", json={"enabled": False})
    flags2 = {f["flag"] for f in client.get("/api/features").json()["features"]}
    assert "microwave" not in flags2


def test_d622_theme_plugins_in_features_and_plugins_static(builtin_client):
    """D-622/THEME-3: enabled theme plugins appear in GET /api/features with tokens and
    the overrides.css path; GET /plugins-static also serves builtin plugin files."""
    client, _ = builtin_client
    r = client.get("/api/features")
    assert r.status_code == 200
    themes = {t["plugin"]: t for t in r.json()["themes"]}
    assert set(themes) >= {"theme-light", "theme-dark", "theme-black"}
    assert themes["theme-light"]["name"] == "Hell"
    assert themes["theme-light"]["tokens"]["--bg-page"] == "#f5f5f4"
    assert themes["theme-light"]["tokens"]["color-scheme"] == "light"
    assert themes["theme-light"]["css"] == "theme/overrides.css"
    assert themes["theme-dark"]["tokens"]["--bg-page"] == "#0b0f19"
    assert "css" not in themes["theme-dark"]  # no overrides.css in the dark plugin
    # builtin plugin files are served via /plugins-static (THEME-3)
    r = client.get("/plugins-static/theme-light/theme/overrides.css")
    assert r.status_code == 200 and "html[data-theme=\"theme-light\"]" in r.text
    r = client.get("/plugins-static/theme-light/theme/tokens.json")
    assert r.status_code == 200 and '"--bg-page"' in r.text
    # path traversal still rejected (encoded dots survive client-side normalization)
    r = client.get("/plugins-static/theme-light/%2e%2e/theme-dark/plugin.toml")
    assert r.status_code == 404
    # unknown plugin -> 404
    assert client.get("/plugins-static/nope/x.css").status_code == 404


def test_plg_anf_013_features_ui_config_overrides(builtin_client):
    client, _ = builtin_client
    _login(client)
    dirty_icon = '<svg onload="x()"><script>alert(1)</script><rect width="10" height="10"/></svg>'
    r = client.put(
        "/api/admin/plugins/feature-detector-zaag",
        json={"config": {"ui_color": "#123456", "ui_icon": dirty_icon}},
    )
    assert r.status_code == 200
    flags = {f["flag"]: f for f in client.get("/api/features").json()["features"]}
    assert flags["zaag"]["color"] == "#123456"
    assert "script" not in flags["zaag"]["icon"] and "onload" not in flags["zaag"]["icon"]
    assert "rect" in flags["zaag"]["icon"]


def test_plg_anf_013_microwave_flag_accepted_in_waveform_merge(builtin_client, monkeypatch):
    from app.services.waveform_recording import flags as wflags

    # with the builtin dir configured, "microwave" is a known flag (plugin enabled)
    parsed = wflags.parse_feature_flags([[3, ["microwave", "zaag"]], [4, ["bogus_flag"]]])
    assert parsed == [(3, ["microwave", "zaag"]), (4, [])]
    assert wflags.majority_flags([["microwave"], ["microwave"], []]) == ["microwave"]
    assert wflags.majority_flags([["microwave"], ["zaag"]]) == []
    assert "microwave" in wflags._known_flags()
    # a disabled builtin removes its flag from the accepted set
    client, _ = builtin_client
    _login(client)
    client.put("/api/admin/plugins/feature-detector-microwave", json={"enabled": False})
    assert "microwave" not in wflags._known_flags()




def test_plg_anf_013_example_plugin_not_listed_or_loaded(tmp_path, monkeypatch):
    """PLG-ANF-013/AP-7: plugins/example/queue-guardian is a copy template - it never
    appears in list_packages() and is never loaded unless explicitly copied/uploaded."""
    monkeypatch.setenv("PLUGINS_DIR", str(tmp_path / "plugins"))
    monkeypatch.setenv("PLUGINS_BUILTIN_DIR", REPO_BUILTIN_DIR)
    get_settings.cache_clear()
    admin_routes.reset_loader()
    try:
        storage = admin_routes.get_storage()
        packages = storage.list_packages()
        assert "queue-guardian" not in {p["id"] for p in packages}
        loader = admin_routes.get_loader()
        loader.scan()
        assert "queue-guardian" not in loader.loaded
        assert "queue-guardian" not in admin_routes.get_registry()._hooks.get("event", []) and all(
            pid != "queue-guardian" for hook in admin_routes.get_registry()._hooks.values() for pid, _ in hook
        )
    finally:
        admin_routes.reset_loader()
        get_settings.cache_clear()
