"""Example full-conversion plugin (PLG-ANF-012): queue-guardian.

Demonstrates the two plugin mechanisms end to end:
- `event` hook on_song_added: vetoes submissions whose track id is listed in
  the admin-editable config default `blocked_track_ids` (queue behavior change),
  everything else is logged.
- `admin.ui` descriptor: contributes an admin tab rendered from dist/bundle.js.
"""

import logging

logger = logging.getLogger("lan-playlist.plugins.queue-guardian")

PLUGIN_ID = "queue-guardian"

# Admin-editable via PUT /api/admin/plugins/{id} (config_defaults land in state.json);
# kept as a module-level mirror so the example works without any state entry.
_CONFIG = {"blocked_track_ids": []}


def _blocked() -> set:
    return {str(t) for t in _CONFIG.get("blocked_track_ids", [])}


def _on_event(name, ctx):
    if name != "on_song_added":
        return None
    track_id = str(ctx.get("track_id") or "")
    if track_id and track_id in _blocked():
        logger.info("on_song_added: veto track %s (blocked by %s)", track_id, PLUGIN_ID)
        return {"veto": "Dieser Track ist durch das Plugin queue-guardian gesperrt."}
    logger.info("on_song_added: track %s by user %s accepted", track_id, ctx.get("user_id"))
    return None


def _admin_ui():
    return {
        "tab": {
            "key": "queue-guardian",
            "label": "Queue-Wächter",
            "permission": "plugins.manage",
            "bundle": "dist/bundle.js",
        }
    }


def register(registry):
    registry.register("event", PLUGIN_ID, _on_event)
    registry.register("admin.ui", PLUGIN_ID, _admin_ui)
