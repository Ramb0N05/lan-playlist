"""Example plugin tests (PLG-ANF-012): the queue-guardian example under
plugins/example/ loads via the loader, registers its event + admin.ui hooks,
and the on_song_added veto works through emit_event. No real Spotify calls."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.plugins.loader import PluginLoader  # noqa: E402
from app.plugins.registry import emit_event, get_registry  # noqa: E402
from app.plugins.storage import PluginStorage  # noqa: E402

EXAMPLE_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "plugins", "example", "queue-guardian")


def test_example_plugin_loads_and_registers_hooks(tmp_path):
    storage = PluginStorage(tmp_path / "plugins")
    loader = PluginLoader(storage)
    loader.load_dir(EXAMPLE_DIR)
    try:
        assert "queue-guardian" in loader.loaded
        registry = get_registry()
        assert "queue-guardian" in registry.plugins_on("event")
        assert "queue-guardian" in registry.plugins_on("admin.ui")
        descriptor = registry.admin_ui_descriptors()[0]()
        assert descriptor["tab"]["key"] == "queue-guardian"
        assert descriptor["tab"]["bundle"] == "dist/bundle.js"
    finally:
        loader.unload("queue-guardian")
    assert "queue-guardian" not in get_registry().plugins_on("event")


def test_example_plugin_veto_on_blocked_track(tmp_path):
    storage = PluginStorage(tmp_path / "plugins")
    loader = PluginLoader(storage)
    loader.load_dir(EXAMPLE_DIR)
    try:
        registry = get_registry()
        handler = [fn for pid, fn in registry._hooks["event"] if pid == "queue-guardian"][0]
        # not blocked -> no veto
        assert emit_event("on_song_added", {"track_id": "abc123", "user_id": 1}) is None
        # blocked via the plugin's config mirror -> veto message
        import importlib

        mod = importlib.import_module([m for m in loader.loaded["queue-guardian"]["module_names"]][0])
        mod._CONFIG["blocked_track_ids"] = ["abc123"]
        veto = emit_event("on_song_added", {"track_id": "abc123", "user_id": 1})
        assert veto is not None and "queue-guardian" in veto
        assert handler is not None
    finally:
        loader.unload("queue-guardian")
