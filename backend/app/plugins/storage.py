"""Plugin package storage in the PLUGINS_DIR volume (PLG-ANF-002, DEC-1, VOL-1).

Layout below plugins_dir:
  incoming/<id>-<version>.zip        uploaded via the admin API, not yet activated
  installed/<id>-<version>/          extracted package
  state.json                        enabled/pin/config state, last-write-wins + audit
"""

from __future__ import annotations

import json
import logging
import shutil
import zipfile
from pathlib import Path

from .manifest import MANIFEST_NAME, SIGNATURE_ENTRY, PluginError, parse_manifest
from .signature import verify_signature

logger = logging.getLogger("lan-playlist.plugins")


class PluginStorage:
    def __init__(self, root: Path, signing_pubkey: str | None = None, allow_unsigned: bool = True, builtin_dir: Path | None = None):
        self.root = Path(root)
        self.signing_pubkey = signing_pubkey or None
        self.allow_unsigned = bool(allow_unsigned)
        self.builtin_dir = Path(builtin_dir) if builtin_dir else None
        self._state_path = self.root / "state.json"

    @property
    def incoming_dir(self) -> Path:
        return self.root / "incoming"

    @property
    def installed_dir(self) -> Path:
        return self.root / "installed"

    def ensure_layout(self) -> None:
        self.incoming_dir.mkdir(parents=True, exist_ok=True)
        self.installed_dir.mkdir(parents=True, exist_ok=True)

    # --- state.json --------------------------------------------------------

    def load_state(self) -> dict:
        try:
            with self._state_path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("plugins"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"plugins": {}}

    def save_state(self, state: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
        tmp.replace(self._state_path)

    def plugin_state(self, plugin_id: str) -> dict:
        return self.load_state()["plugins"].setdefault(plugin_id, {"enabled": True, "pin_version": None, "config": {}})

    def set_plugin_state(self, plugin_id: str, enabled=None, pin_version=None, config=None) -> dict:
        state = self.load_state()
        entry = state["plugins"].setdefault(plugin_id, {"enabled": True, "pin_version": None, "config": {}})
        if enabled is not None:
            entry["enabled"] = bool(enabled)
        if pin_version is not None:
            entry["pin_version"] = pin_version or None
        if config is not None:
            entry["config"] = dict(config)
        self.save_state(state)
        return entry

    # --- packages ----------------------------------------------------------

    def store_incoming(self, filename: str, data: bytes) -> Path:
        if not filename.endswith(".zip"):
            raise PluginError("invalid_package", "nur .zip Pakete erlaubt")
        self.ensure_layout()
        safe_name = Path(filename).name
        target = self.incoming_dir / safe_name
        target.write_bytes(data)
        return target

    def read_zip_spec(self, zip_path: Path) -> tuple:
        """Return (spec, signed) for a zip after manifest + signature validation."""
        try:
            with zipfile.ZipFile(zip_path) as zf:
                if MANIFEST_NAME not in zf.namelist():
                    raise PluginError("invalid_manifest", "zip is missing plugin.toml")
                spec = parse_manifest(zf.read(MANIFEST_NAME).decode("utf-8"))
                has_sig = SIGNATURE_ENTRY in zf.namelist()
        except zipfile.BadZipFile:
            raise PluginError("invalid_package", f"{zip_path.name} is not a zip archive")
        signed = False
        if self.signing_pubkey:
            if not has_sig or not verify_signature(zip_path, self.signing_pubkey):
                if not (self.allow_unsigned and self.plugin_state(spec.id).get("approved_unsigned")):
                    raise PluginError("bad_signature", f"plugin {spec.id} has no valid ed25519 signature")
            else:
                signed = True
        return spec, signed

    def install_zip(self, zip_path: Path, approve_unsigned: bool = False) -> tuple:
        """Validate + extract a zip into installed/<id>-<version>; returns (spec, signed)."""
        spec, signed = self.read_zip_spec(zip_path)
        if approve_unsigned:
            state = self.load_state()
            entry = state["plugins"].setdefault(spec.id, {"enabled": True, "pin_version": None, "config": {}})
            entry["approved_unsigned"] = True
            self.save_state(state)
            spec, signed = self.read_zip_spec(zip_path)
        pin = self.plugin_state(spec.id).get("pin_version")
        if pin and pin != spec.version:
            raise PluginError("pin_mismatch", f"plugin {spec.id} is pinned to {pin}, got {spec.version}")
        target_dir = self.installed_dir / f"{spec.id}-{spec.version}"
        if target_dir.exists():
            shutil.rmtree(target_dir)
        self.installed_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(target_dir)
        logger.info("plugin installed: %s %s -> %s", spec.id, spec.version, target_dir)
        return spec, signed

    def builtin_dir_for(self, plugin_id: str) -> Path | None:
        """PLG-ANF-013: package dir of a builtin plugin (read-only, shipped in the image)."""
        if self.builtin_dir is None or not self.builtin_dir.is_dir():
            return None
        for pkg_dir in sorted(self.builtin_dir.iterdir()):
            if pkg_dir.is_dir() and (pkg_dir / MANIFEST_NAME).is_file():
                try:
                    spec = parse_manifest((pkg_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
                except PluginError:
                    continue
                if spec.id == plugin_id:
                    return pkg_dir
        return None

    def is_builtin(self, plugin_id: str) -> bool:
        return self.builtin_dir_for(plugin_id) is not None

    def list_packages(self) -> list:
        """All installed packages merged with state.json, for listing/UI. PLG-ANF-013:
        builtin plugins from the read-only builtin dir are merged in as well (marked
        builtin: true); state.json entries for builtin ids apply regardless."""
        state = self.load_state()["plugins"]
        entries = {}
        if self.builtin_dir is not None and self.builtin_dir.is_dir():
            for pkg_dir in sorted(self.builtin_dir.iterdir()):
                if not pkg_dir.is_dir():
                    continue
                manifest_path = pkg_dir / MANIFEST_NAME
                if not manifest_path.is_file():
                    continue
                try:
                    spec = parse_manifest(manifest_path.read_text(encoding="utf-8"))
                except PluginError:
                    continue
                st = state.get(spec.id, {})
                entries[spec.id] = {
                    "id": spec.id,
                    "name": spec.name,
                    "version": spec.version,
                    "kind": spec.kind,
                    "targets": spec.targets,
                    "restart_required": spec.restart_required,
                    "signed": False,
                    "enabled": st.get("enabled", True),
                    "pin_version": None,
                    "config": st.get("config", {}),
                    "config_defaults": spec.config_defaults,
                    "ui": spec.ui,
                    "path": str(pkg_dir),
                    "builtin": True,
                }
        if self.installed_dir.is_dir():
            for pkg_dir in sorted(self.installed_dir.iterdir()):
                if not pkg_dir.is_dir():
                    continue
                manifest_path = pkg_dir / MANIFEST_NAME
                if not manifest_path.is_file():
                    continue
                try:
                    spec = parse_manifest(manifest_path.read_text(encoding="utf-8"))
                except PluginError:
                    continue
                st = state.get(spec.id, {})
                entries[spec.id] = {
                    "id": spec.id,
                    "name": spec.name,
                    "version": spec.version,
                    "kind": spec.kind,
                    "targets": spec.targets,
                    "restart_required": spec.restart_required,
                    "signed": (pkg_dir / SIGNATURE_ENTRY).exists() and bool(self.signing_pubkey),
                    "enabled": st.get("enabled", True),
                    "pin_version": st.get("pin_version"),
                    "config": st.get("config", {}),
                    "config_defaults": spec.config_defaults,
                    "ui": spec.ui,
                    "path": str(pkg_dir),
                    "builtin": entries.get(spec.id, {}).get("builtin", False),
                }
        for pid, st in state.items():
            if pid not in entries:
                entries[pid] = {
                    "id": pid, "name": pid, "version": None, "kind": None, "targets": [],
                    "restart_required": False, "signed": False,
                    "enabled": st.get("enabled", False), "pin_version": st.get("pin_version"),
                    "config": st.get("config", {}), "config_defaults": {}, "ui": {}, "path": None,
                    "builtin": False,
                }
        return [entries[k] for k in sorted(entries)]

    def installed_dir_for(self, plugin_id: str) -> Path | None:
        if not self.installed_dir.is_dir():
            return None
        for pkg_dir in sorted(self.installed_dir.glob(f"{plugin_id}-*")):
            if pkg_dir.is_dir():
                return pkg_dir
        return None

    def remove(self, plugin_id: str) -> bool:
        removed = False
        pkg_dir = self.installed_dir_for(plugin_id)
        if pkg_dir is not None:
            shutil.rmtree(pkg_dir, ignore_errors=True)
            removed = True
        for z in self.incoming_dir.glob(f"{plugin_id}-*.zip") if self.incoming_dir.is_dir() else []:
            z.unlink(missing_ok=True)
            removed = True
        state = self.load_state()
        if plugin_id in state.get("plugins", {}):
            del state["plugins"][plugin_id]
            self.save_state(state)
            removed = True
        return removed
