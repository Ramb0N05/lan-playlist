"""Backend plugin hook registry (PLG-ANF-003).

Hooks: router, middleware, scheduler.job, event (on_heartbeat, on_song_added,
on_playback_command, ...), service.override, db.migrate, admin.ui.
Plugins register callables/descriptors per hook; full-conversion hooks
(service.override, *.replace) may replace core modules via manifest `replaces`.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("lan-playlist.plugins")


class PluginRegistry:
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

    def plugins_on(self, hook: str) -> list:
        return [pid for pid, _ in self._hooks.get(hook, [])]

    def routers(self) -> list:
        """APIRouter objects contributed via the `router` hook (MOD-B5)."""
        return [fn for fn in self.handlers("router") if hasattr(fn, "routes")]

    def admin_ui_descriptors(self) -> list:
        return [fn for fn in self.handlers("admin.ui")]


_registry = PluginRegistry()


def get_registry() -> PluginRegistry:
    return _registry


def emit_event(name: str, ctx: dict) -> str | None:
    """PLG-ANF-012: fire an `event` hook (e.g. on_song_added). Each handler gets
    (name, ctx) and may return {"veto": "..."}; the first veto message wins.
    Handler errors are logged and never break the core flow."""
    for fn in _registry.handlers("event"):
        try:
            result = fn(name, ctx)
        except Exception:
            logger.exception("event hook %s failed", name)
            continue
        if isinstance(result, dict) and result.get("veto"):
            return str(result["veto"])
    return None
