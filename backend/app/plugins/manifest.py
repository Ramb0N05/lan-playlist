"""Plugin manifest parsing and validation (PLG-ANF-001).

Every plugin package is a zip with a mandatory plugin.toml; the schema is shared
with the daemon plugin host (daemon/daemon/plugin_host.py).
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field

PLUGIN_KINDS = ("python", "javascript", "config", "theme")
PLUGIN_TARGETS = ("backend", "daemon", "frontend")
MANIFEST_NAME = "plugin.toml"
SIGNATURE_ENTRY = "signature.asc"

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
    """Parse and validate a plugin.toml manifest; raises PluginError."""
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
