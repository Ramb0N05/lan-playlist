"""Backend plugin loader (PLG-ANF-005): importlib-based loading of python plugins
targeting the backend (DEC-2: backend receives python/config/theme plugins only,
javascript plugins are frontend bundles).

Lifecycle: load = validate + extract + import + register(registry); enable/disable =
state.json flag + hot (de)activation via the registry; uninstall = deregister +
remove from sys.modules + delete the package dir.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path

from .manifest import MANIFEST_NAME, PluginError, parse_manifest
from .registry import PluginRegistry, get_registry
from .storage import PluginStorage

logger = logging.getLogger("lan-playlist.plugins")


class PluginLoader:
    def __init__(self, storage: PluginStorage, registry: PluginRegistry | None = None):
        self.storage = storage
        self.registry = registry or get_registry()
        self.loaded: dict[str, dict] = {}

    def scan(self) -> list:
        """Load every installed package whose state is not disabled; returns ids."""
        loaded = []
        installed = self.storage.installed_dir
        if not installed.is_dir():
            return loaded
        for pkg_dir in sorted(installed.iterdir()):
            if not pkg_dir.is_dir() or not (pkg_dir / MANIFEST_NAME).is_file():
                continue
            try:
                spec = parse_manifest((pkg_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
                if not self.storage.plugin_state(spec.id).get("enabled", True):
                    continue
                self.load_dir(pkg_dir)
                loaded.append(spec.id)
            except PluginError as exc:
                logger.warning("plugin load failed for %s: %s (%s)", pkg_dir.name, exc.message, exc.code)
        return loaded

    def load_dir(self, pkg_dir: Path) -> None:
        pkg_dir = Path(pkg_dir)
        spec = parse_manifest((pkg_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        self._load_spec(spec, pkg_dir)

    def load_zip(self, zip_path: Path, approve_unsigned: bool = False):
        spec, signed = self.storage.install_zip(zip_path, approve_unsigned=approve_unsigned)
        pkg_dir = self.storage.installed_dir / f"{spec.id}-{spec.version}"
        self._load_spec(spec, pkg_dir)
        return spec

    def _load_spec(self, spec, pkg_dir: Path) -> None:
        pin = self.storage.plugin_state(spec.id).get("pin_version")
        if pin and pin != spec.version:
            raise PluginError("pin_mismatch", f"plugin {spec.id} pinned to {pin}, got {spec.version}")
        module_names = []
        for mod in spec.modules:
            if mod.target != "backend":
                continue  # DEC-2: backend loads python modules only
            entry_path = pkg_dir / mod.entry
            if not entry_path.is_file():
                raise PluginError("invalid_package", f"entry {mod.entry} missing in {spec.id}")
            module_name = f"lan_playlist_backend_plugin_{spec.id}_{spec.version}".replace("-", "_")
            spec_from = importlib.util.spec_from_file_location(module_name, entry_path)
            module = importlib.util.module_from_spec(spec_from)
            sys.modules[module_name] = module
            spec_from.loader.exec_module(module)
            module_names.append(module_name)
            register = getattr(module, "register", None)
            if callable(register):
                register(self.registry)
            router = getattr(module, "router", None)
            if router is not None and "router" in mod.hooks:
                self.registry.register("router", spec.id, router)
        self.loaded[spec.id] = {
            "spec": spec,
            "path": str(pkg_dir),
            "module_names": module_names,
            "enabled": True,
        }
        logger.info("backend plugin loaded: %s %s (kind=%s)", spec.id, spec.version, spec.kind)

    def unload(self, plugin_id: str) -> None:
        entry = self.loaded.pop(plugin_id, None)
        if entry is None:
            return
        self.registry.deregister_plugin(plugin_id)
        for module_name in entry["module_names"]:
            sys.modules.pop(module_name, None)

    def enable(self, plugin_id: str) -> dict:
        self.storage.set_plugin_state(plugin_id, enabled=True)
        if plugin_id not in self.loaded:
            pkg_dir = self.storage.installed_dir_for(plugin_id)
            if pkg_dir is None:
                raise PluginError("not_found", f"no installed package for {plugin_id}")
            self.load_dir(pkg_dir)
        return {"ok": True, "id": plugin_id, "enabled": True}

    def disable(self, plugin_id: str) -> dict:
        self.storage.set_plugin_state(plugin_id, enabled=False)
        self.unload(plugin_id)
        return {"ok": True, "id": plugin_id, "enabled": False}

    def uninstall(self, plugin_id: str) -> dict:
        self.unload(plugin_id)
        self.storage.remove(plugin_id)
        return {"ok": True, "uninstalled": plugin_id}

    def reload(self, plugin_id: str) -> dict:
        entry = self.loaded.get(plugin_id)
        pkg_dir = Path(entry["path"]) if entry else self.storage.installed_dir_for(plugin_id)
        if pkg_dir is None:
            raise PluginError("not_found", f"no installed package for {plugin_id}")
        spec = parse_manifest((pkg_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        if spec.restart_required:
            raise PluginError("restart_required", f"plugin {plugin_id} requires an app restart")
        self.unload(plugin_id)
        self._load_spec(spec, pkg_dir)
        return {"ok": True, "id": plugin_id, "reloaded": True}

    def status(self) -> list:
        packages = {p["id"]: p for p in self.storage.list_packages()}
        for pid, entry in self.loaded.items():
            if pid in packages:
                packages[pid]["loaded"] = True
                packages[pid]["hooks"] = sorted({h for h, lst in self.registry._hooks.items() if any(p == pid for p, _ in lst)})
        for p in packages.values():
            p.setdefault("loaded", False)
            p.setdefault("hooks", [])
        return [packages[k] for k in sorted(packages)]
