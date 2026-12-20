"""Daemon plugin host (PLG-ANF-001..008).

Loads plugin packages from a local `plugins_dir` (DEC-1: manual loading by dropping
a zip or an unpacked directory there) and from zips uploaded through the listener's
POST /plugins/upload endpoint (PLG-ANF-008). Packages are zips with a mandatory
plugin.toml manifest and an optional detached ed25519 signature in signature.asc
over the SHA-256 of the zip content without the signature entry (DEC-4).

Storage layout below plugins_dir:
  incoming/<id>-<version>.zip        uploaded, validated, awaiting activation
  installed/<id>-<version>/          extracted package
  state.json                          enabled/pin/approval state (last-write-wins)

Python modules are loaded via importlib from the extracted package dir; the entry
module's register(registry) call attaches hooks. enable/disable hot-(de)activates
through the registry unless the manifest sets restart_required = true.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import re
import shutil
import sys
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

PLUGIN_KINDS = ("python", "javascript", "config", "theme")
PLUGIN_TARGETS = ("backend", "daemon", "frontend")
MANIFEST_NAME = "plugin.toml"
SIGNATURE_ENTRY = "signature.asc"
# RSK-7: heartbeat fields contributed by plugins are byte-limited
MAX_HEARTBEAT_FIELD_BYTES = 16 * 1024

_ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


class PluginError(Exception):
    """Defined plugin error; `code` is a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class PluginModule:
    target: str
    entry: str
    hooks: list = field(default_factory=list)


@dataclass
class PluginSpec:
    id: str
    name: str
    version: str
    kind: str
    targets: list
    restart_required: bool = False
    signature: str | None = None
    modules: list = field(default_factory=list)
    config_defaults: dict = field(default_factory=dict)
    ui: dict = field(default_factory=dict)
    replaces: list = field(default_factory=list)


def parse_manifest(text: str) -> PluginSpec:
    """PLG-ANF-001: parse and validate a plugin.toml manifest; raises PluginError."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PluginError("invalid_manifest", f"plugin.toml is not valid TOML: {exc}")
    plugin = data.get("plugin")
    if not isinstance(plugin, dict):
        raise PluginError("invalid_manifest", "plugin.toml missing [plugin] table")
    pid = plugin.get("id")
    if not isinstance(pid, str) or not _ID_RE.match(pid):
        raise PluginError("invalid_manifest", "plugin.id must be a kebab-case string")
    name = plugin.get("name")
    if not isinstance(name, str) or not name.strip():
        raise PluginError("invalid_manifest", "plugin.name must be a non-empty string")
    version = plugin.get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        raise PluginError("invalid_manifest", "plugin.version must be semver (x.y.z)")
    kind = plugin.get("kind")
    if kind not in PLUGIN_KINDS:
        raise PluginError("invalid_manifest", f"plugin.kind must be one of {PLUGIN_KINDS}")
    targets = plugin.get("targets")
    if not isinstance(targets, list) or not targets or any(t not in PLUGIN_TARGETS for t in targets):
        raise PluginError("invalid_manifest", f"plugin.targets must be a non-empty subset of {PLUGIN_TARGETS}")
    modules = []
    for mod in data.get("modules", []):
        if not isinstance(mod, dict) or not mod.get("target") or not mod.get("entry"):
            raise PluginError("invalid_manifest", "each [[modules]] entry needs target and entry")
        if mod["target"] not in PLUGIN_TARGETS:
            raise PluginError("invalid_manifest", f"module target {mod['target']!r} not in {PLUGIN_TARGETS}")
        hooks = mod.get("hooks", [])
        if not isinstance(hooks, list) or any(not isinstance(h, str) for h in hooks):
            raise PluginError("invalid_manifest", "module hooks must be a list of strings")
        modules.append(PluginModule(target=mod["target"], entry=str(mod["entry"]), hooks=list(hooks)))
    config_defaults = data.get("config_defaults", {})
    if not isinstance(config_defaults, dict):
        raise PluginError("invalid_manifest", "[config_defaults] must be a table")
    ui = data.get("ui", {})
    if not isinstance(ui, dict):
        raise PluginError("invalid_manifest", "[ui] must be a table")
    replaces = plugin.get("replaces", [])
    if not isinstance(replaces, list) or any(not isinstance(r, str) for r in replaces):
        raise PluginError("invalid_manifest", "plugin.replaces must be a list of strings")
    return PluginSpec(
        id=pid,
        name=name,
        version=version,
        kind=kind,
        targets=list(targets),
        restart_required=bool(plugin.get("restart_required", False)),
        signature=plugin.get("signature"),
        modules=modules,
        config_defaults=dict(config_defaults),
        ui=dict(ui),
        replaces=list(replaces),
    )


def zip_digest_without_signature(zf: zipfile.ZipFile) -> bytes:
    """Deterministic SHA-256 over the zip content excluding signature.asc."""
    h = hashlib.sha256()
    for info in zf.infolist():
        if info.filename == SIGNATURE_ENTRY:
            continue
        h.update(info.filename.encode("utf-8"))
        h.update(b"\0")
        h.update(zf.read(info))
    return h.digest()


def verify_signature(zip_path: Path, pubkey_hex: str) -> bool:
    """PLG-ANF-007: verify the detached ed25519 signature in signature.asc."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex))
    except (ValueError, TypeError):
        raise PluginError("invalid_pubkey", "signing_pubkey is not a valid ed25519 hex key")
    with zipfile.ZipFile(zip_path) as zf:
        if SIGNATURE_ENTRY not in zf.namelist():
            return False
        raw = zf.read(SIGNATURE_ENTRY).decode("utf-8", "replace").strip()
        raw = raw.removeprefix("ed25519:").strip()
        try:
            signature = bytes.fromhex(raw)
        except ValueError:
            return False
        digest = zip_digest_without_signature(zf)
    try:
        key.verify(signature, digest)
        return True
    except Exception:
        return False


def sign_zip(zip_path: Path, private_key) -> None:
    """Write signature.asc into the zip (helper for packaging and tests)."""
    with zipfile.ZipFile(zip_path) as zf:
        digest = zip_digest_without_signature(zf)
    signature = private_key.sign(digest).hex()
    with zipfile.ZipFile(zip_path, "a") as zf:
        zf.writestr(SIGNATURE_ENTRY, f"ed25519:{signature}")


class PluginRegistry:
    """PLG-ANF-003: central hook registry; plugins attach callables per hook name."""

    def __init__(self):
        self._hooks: dict[str, list] = {}

    def register(self, hook: str, plugin_id: str, fn) -> None:
        entries = self._hooks.setdefault(hook, [])
        if all(pid != plugin_id or existing is not fn for pid, existing in entries):
            entries.append((plugin_id, fn))

    def deregister_plugin(self, plugin_id: str) -> None:
        for hook in list(self._hooks):
            self._hooks[hook] = [(pid, fn) for pid, fn in self._hooks[hook] if pid != plugin_id]
            if not self._hooks[hook]:
                del self._hooks[hook]

    def handlers(self, hook: str) -> list:
        return [fn for _, fn in self._hooks.get(hook, [])]

    def hooks_of(self, plugin_id: str) -> list:
        return [hook for hook, entries in self._hooks.items() if any(pid == plugin_id for pid, _ in entries)]


class PluginHost:
    """PLG-ANF-005/006/007/008: scan, load, control and report plugins."""

    def __init__(self, plugins_dir, enabled: bool = True, allow_unsigned: bool = True, signing_pubkey: str | None = None):
        self.plugins_dir = Path(plugins_dir)
        self.enabled = bool(enabled)
        self.allow_unsigned = bool(allow_unsigned)
        self.signing_pubkey = signing_pubkey
        self.registry = PluginRegistry()
        self.commands: dict = {}
        self._command_owners: dict[str, str] = {}
        self.plugins: dict[str, dict] = {}
        self._state_path = self.plugins_dir / "state.json"
        self._state = self._load_state()

    # --- state -----------------------------------------------------------

    def _load_state(self) -> dict:
        try:
            with self._state_path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("plugins"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"plugins": {}}

    def _save_state(self) -> None:
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(self._state, fh, indent=2, sort_keys=True)
        tmp.replace(self._state_path)

    def _plugin_state(self, plugin_id: str) -> dict:
        return self._state["plugins"].setdefault(
            plugin_id, {"enabled": True, "pin_version": None, "approved_unsigned": False, "config": {}}
        )

    # --- loading ---------------------------------------------------------

    def scan(self) -> list:
        """PLG-ANF-005: load every package under plugins_dir (installed dirs and
        incoming zips) whose manifest is not locally disabled; returns loaded ids."""
        if not self.enabled:
            return []
        loaded = []
        installed = self.plugins_dir / "installed"
        if installed.is_dir():
            for pkg_dir in sorted(installed.iterdir()):
                if pkg_dir.is_dir():
                    try:
                        self.load_dir(pkg_dir)
                        loaded.append(pkg_dir.name)
                    except PluginError as exc:
                        logger.warning("plugin load failed for %s: %s (%s)", pkg_dir.name, exc.message, exc.code)
        incoming = self.plugins_dir / "incoming"
        if incoming.is_dir():
            for zip_path in sorted(incoming.glob("*.zip")):
                try:
                    spec = self.load_zip(zip_path)
                    loaded.append(spec.id)
                except PluginError as exc:
                    logger.warning("plugin zip load failed for %s: %s (%s)", zip_path.name, exc.message, exc.code)
        return loaded

    def load_zip(self, zip_path: Path, approve_unsigned: bool = False) -> PluginSpec:
        """Validate manifest + signature, extract to installed/<id>-<version>, load."""
        zip_path = Path(zip_path)
        try:
            with zipfile.ZipFile(zip_path) as zf:
                names = zf.namelist()
                if MANIFEST_NAME not in names:
                    raise PluginError("invalid_manifest", "zip is missing plugin.toml")
                spec = parse_manifest(zf.read(MANIFEST_NAME).decode("utf-8"))
                has_sig = SIGNATURE_ENTRY in names
                if self.signing_pubkey:
                    if not has_sig or not verify_signature(zip_path, self.signing_pubkey):
                        approved = approve_unsigned and self.allow_unsigned and self._plugin_state(spec.id).get("approved_unsigned")
                        if not approved:
                            raise PluginError("bad_signature", f"plugin {spec.id} has no valid ed25519 signature")
                signed = bool(self.signing_pubkey and has_sig and verify_signature(zip_path, self.signing_pubkey)) if self.signing_pubkey else False
        except zipfile.BadZipFile:
            raise PluginError("invalid_package", f"{zip_path.name} is not a zip archive")
        target_dir = self.plugins_dir / "installed" / f"{spec.id}-{spec.version}"
        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(target_dir)
        self._load_spec(spec, target_dir, signed=signed)
        return spec

    def load_dir(self, pkg_dir: Path) -> PluginSpec:
        """Load an already extracted package directory (manual loading, DEC-1)."""
        pkg_dir = Path(pkg_dir)
        manifest_path = pkg_dir / MANIFEST_NAME
        if not manifest_path.is_file():
            raise PluginError("invalid_manifest", f"{pkg_dir.name} is missing plugin.toml")
        spec = parse_manifest(manifest_path.read_text(encoding="utf-8"))
        sig_path = pkg_dir / SIGNATURE_ENTRY
        signed = False
        if self.signing_pubkey and sig_path.is_file():
            signed = self._verify_dir_signature(pkg_dir)
            if not signed:
                raise PluginError("bad_signature", f"plugin {spec.id} has no valid ed25519 signature")
        self._load_spec(spec, pkg_dir, signed=signed)
        return spec

    def _verify_dir_signature(self, pkg_dir: Path) -> bool:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        try:
            key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(self.signing_pubkey))
            raw = (pkg_dir / SIGNATURE_ENTRY).read_text(encoding="utf-8").strip().removeprefix("ed25519:").strip()
            h = hashlib.sha256()
            for path in sorted(p for p in pkg_dir.rglob("*") if p.is_file() and p.name != SIGNATURE_ENTRY):
                h.update(str(path.relative_to(pkg_dir)).encode("utf-8"))
                h.update(b"\0")
                h.update(path.read_bytes())
            key.verify(bytes.fromhex(raw), h.digest())
            return True
        except Exception:
            return False

    def _load_spec(self, spec: PluginSpec, pkg_dir: Path, signed: bool) -> None:
        # pinning (PLG-ANF-007): a configured pin_version rejects other versions
        pin = self._plugin_state(spec.id).get("pin_version")
        if pin and pin != spec.version:
            raise PluginError("pin_mismatch", f"plugin {spec.id} pinned to {pin}, got {spec.version}")
        module_names = []
        for mod in spec.modules:
            if mod.target != "daemon":
                continue  # DEC-2: daemon loads python modules only
            entry_path = pkg_dir / mod.entry
            if not entry_path.is_file():
                raise PluginError("invalid_package", f"entry {mod.entry} missing in {spec.id}")
            module_name = f"lan_playlist_plugin_{spec.id}_{spec.version}".replace("-", "_")
            spec_from = importlib.util.spec_from_file_location(module_name, entry_path)
            module = importlib.util.module_from_spec(spec_from)
            sys.modules[module_name] = module
            spec_from.loader.exec_module(module)
            module_names.append(module_name)
            register = getattr(module, "register", None)
            if callable(register):
                register(self.registry)
            for hook in mod.hooks:
                if hook == "listener.command":
                    for name, handler in getattr(module, "commands", {}).items():
                        self.commands[name] = handler
                        self._command_owners[name] = spec.id
        self.plugins[spec.id] = {
            "spec": spec,
            "path": str(pkg_dir),
            "enabled": self._plugin_state(spec.id).get("enabled", True),
            "signed": signed,
            "module_names": module_names,
            "restart_required": spec.restart_required,
        }
        if not self.plugins[spec.id]["enabled"]:
            self._deactivate(spec.id)
        logger.info("plugin loaded: %s %s (kind=%s, signed=%s)", spec.id, spec.version, spec.kind, signed)

    def _deactivate(self, plugin_id: str) -> None:
        entry = self.plugins.get(plugin_id)
        if not entry:
            return
        self.registry.deregister_plugin(plugin_id)
        for name in [n for n, owner in self._command_owners.items() if owner == plugin_id]:
            del self.commands[name]
            del self._command_owners[name]
        for module_name in entry["module_names"]:
            sys.modules.pop(module_name, None)
        entry["enabled"] = False

    def _activate(self, plugin_id: str) -> None:
        entry = self.plugins.get(plugin_id)
        if not entry:
            raise PluginError("unknown_plugin", f"unknown plugin: {plugin_id}")
        spec = entry["spec"]
        if entry["restart_required"]:
            raise PluginError("restart_required", f"plugin {plugin_id} requires a daemon restart to activate")
        pkg_dir = Path(entry["path"])
        # reload modules fresh so hooks re-register
        for module_name in entry["module_names"]:
            sys.modules.pop(module_name, None)
        module_names = []
        for mod in spec.modules:
            if mod.target != "daemon":
                continue
            module_name = f"lan_playlist_plugin_{spec.id}_{spec.version}".replace("-", "_")
            spec_from = importlib.util.spec_from_file_location(module_name, pkg_dir / mod.entry)
            module = importlib.util.module_from_spec(spec_from)
            sys.modules[module_name] = module
            spec_from.loader.exec_module(module)
            module_names.append(module_name)
            register = getattr(module, "register", None)
            if callable(register):
                register(self.registry)
            for hook in mod.hooks:
                if hook == "listener.command":
                    for name, handler in getattr(module, "commands", {}).items():
                        self.commands[name] = handler
                        self._command_owners[name] = plugin_id
        entry["module_names"] = module_names
        entry["enabled"] = True

    # --- control surface (plugin_control command, PLG-ANF-008) -----------

    def control(self, action: str, plugin_id: str | None = None, approve_unsigned: bool = False, config: dict | None = None) -> dict:
        if action == "list":
            return {"ok": True, "plugins": self.status()}
        if not plugin_id:
            raise PluginError("invalid_args", "plugin_id required for this action")
        if action == "config":
            # PLG-ANF-013: per-plugin config override (pushed by the backend), stored
            # in state.json; read lazily by the analysis config provider, no reload needed
            if not isinstance(config, dict):
                raise PluginError("invalid_args", "config must be an object")
            self._plugin_state(plugin_id)["config"] = dict(config)
            self._save_state()
            return {"ok": True, "plugin": self._status_entry(plugin_id), "config": dict(config)}
        if action == "enable":
            self._plugin_state(plugin_id)["enabled"] = True
            self._save_state()
            if plugin_id in self.plugins:
                self._activate(plugin_id)
            elif not self._is_builtin(plugin_id):
                self._load_installed(plugin_id)
            # PLG-ANF-013: builtin detectors are (re-)registered by the analysis layer
            # via the enabled provider on the next builtin load
            return {"ok": True, "plugin": self._status_entry(plugin_id)}
        if action == "disable":
            self._plugin_state(plugin_id)["enabled"] = False
            self._save_state()
            if plugin_id in self.plugins:
                self._deactivate(plugin_id)
            return {"ok": True, "plugin": self._status_entry(plugin_id)}
        if action == "uninstall":
            if plugin_id in self.plugins:
                self._deactivate(plugin_id)
                del self.plugins[plugin_id]
            installed = self.plugins_dir / "installed"
            for pkg_dir in installed.glob(f"{plugin_id}-*"):
                shutil.rmtree(pkg_dir, ignore_errors=True)
            self._state.get("plugins", {}).pop(plugin_id, None)
            self._save_state()
            return {"ok": True, "uninstalled": plugin_id}
        if action == "reload":
            if plugin_id not in self.plugins:
                raise PluginError("unknown_plugin", f"unknown plugin: {plugin_id}")
            entry = self.plugins[plugin_id]
            if entry["restart_required"]:
                raise PluginError("restart_required", f"plugin {plugin_id} requires a daemon restart")
            self._deactivate(plugin_id)
            self._load_spec(entry["spec"], Path(entry["path"]), signed=entry["signed"])
            return {"ok": True, "plugin": self._status_entry(plugin_id)}
        if action == "load":
            # called after an upload: the zip sits in incoming/
            incoming = self.plugins_dir / "incoming"
            candidates = sorted(incoming.glob(f"{plugin_id}-*.zip")) if plugin_id else sorted(incoming.glob("*.zip"))
            if not candidates:
                raise PluginError("not_found", f"no uploaded package for {plugin_id}")
            spec = self.load_zip(candidates[-1], approve_unsigned=approve_unsigned)
            return {"ok": True, "plugin": self._status_entry(spec.id)}
        raise PluginError("invalid_args", f"unknown action: {action}")

    def _load_installed(self, plugin_id: str) -> None:
        installed = self.plugins_dir / "installed"
        for pkg_dir in sorted(installed.glob(f"{plugin_id}-*")):
            if pkg_dir.is_dir():
                self.load_dir(pkg_dir)
                return
        raise PluginError("not_found", f"no installed package for {plugin_id}")

    def dispatch_command(self, name: str, args: dict) -> dict | None:
        handler = self.commands.get(name)
        if handler is None:
            return None
        try:
            result = handler(args)
            return result if isinstance(result, dict) else {"ok": bool(result)}
        except Exception as exc:
            logger.exception("plugin command %s failed", name)
            return {"ok": False, "error": {"code": "command_failed", "message": str(exc)}}

    # --- analysis config bridge (PLG-ANF-013) ------------------------------

    def builtin_enabled(self, plugin_id: str) -> bool:
        """PLG-ANF-013: a builtin detector disabled in state.json is not registered."""
        return bool(self._plugin_state(plugin_id).get("enabled", True))

    def _is_builtin(self, plugin_id: str) -> bool:
        from .analysis import api as _analysis_api

        return plugin_id in _analysis_api.builtin_manifests()

    def plugin_config(self, plugin_id: str) -> dict | None:
        """PLG-ANF-013: merged config of a plugin - manifest config_defaults (builtin
        or installed package) overridden by the state.json config."""
        from .analysis import api as _analysis_api

        defaults: dict = {}
        manifests = _analysis_api.builtin_manifests()
        if plugin_id in manifests:
            defaults = dict(manifests[plugin_id].get("config_defaults") or {})
        else:
            installed = self.plugins_dir / "installed"
            if installed.is_dir():
                for pkg_dir in sorted(installed.glob(f"{plugin_id}-*")):
                    if pkg_dir.is_dir() and (pkg_dir / MANIFEST_NAME).is_file():
                        try:
                            spec = parse_manifest((pkg_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
                            defaults = dict(spec.config_defaults)
                        except PluginError:
                            pass
                        break
        if not defaults:
            return None
        cfg = dict(defaults)
        cfg.update(self._plugin_state(plugin_id).get("config") or {})
        return cfg

    # --- heartbeat status (PLG-ANF-008, byte-limited RSK-7) -------------

    def _status_entry(self, plugin_id: str) -> dict:
        entry = self.plugins.get(plugin_id)
        if not entry:
            state = self._plugin_state(plugin_id)
            return {"id": plugin_id, "enabled": state.get("enabled", False), "loaded": False}
        spec = entry["spec"]
        return {
            "id": spec.id,
            "name": spec.name,
            "version": spec.version,
            "kind": spec.kind,
            "targets": spec.targets,
            "enabled": entry["enabled"],
            "signed": entry["signed"],
            "restart_required": entry["restart_required"],
            "pin_version": self._plugin_state(spec.id).get("pin_version"),
            "loaded": True,
        }

    def status(self) -> list:
        entries = [self._status_entry(pid) for pid in self.plugins]
        for pid in self._state.get("plugins", {}):
            if pid not in self.plugins:
                entries.append(self._status_entry(pid))
        raw = json.dumps(entries).encode("utf-8")
        if len(raw) > MAX_HEARTBEAT_FIELD_BYTES:
            entries = entries[: max(1, len(entries) // 2)]
            raw = json.dumps(entries).encode("utf-8")
            while len(raw) > MAX_HEARTBEAT_FIELD_BYTES and entries:
                entries.pop()
                raw = json.dumps(entries).encode("utf-8")
        return entries
