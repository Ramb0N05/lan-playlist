"""Linux playback control (ANF-103, ANF-104): MPRIS via pydbus, volume via pactl sink-input (ANF-104).

MPRIS volume is broken in the Spotify Linux client and must NOT be used;
the OS mixer axis is pactl.
"""

from __future__ import annotations

import logging
import subprocess

logger = logging.getLogger(__name__)

MPRIS_NAME = "org.mpris.MediaPlayer2.spotify"


try:
    import pydbus  # noqa: F401

    _HAS_PYDBUS = True
except ImportError:
    _HAS_PYDBUS = False


def _mpris_call(method: str, *args) -> object:
    if not _HAS_PYDBUS:
        raise RuntimeError("pydbus not installed (install daemon[linux])")
    from pydbus import SessionBus

    bus = SessionBus()
    proxy = bus.get(MPRIS_NAME)
    return getattr(proxy, method)(*args)


_warned_missing = set()


def _safe(fn, fallback):
    try:
        return fn()
    except Exception as exc:
        if isinstance(exc, (ImportError, RuntimeError)) and "pydbus" in str(exc):
            if "pydbus" not in _warned_missing:
                _warned_missing.add("pydbus")
                logger.info("pydbus not available - MPRIS control disabled (install daemon[linux])")
        else:
            logger.warning("%s failed: %s", getattr(fn, "__name__", "call"), exc)
        return fallback


def play() -> bool:
    return _safe(lambda: _mpris_call("Play") or True, False)


def pause() -> bool:
    return _safe(lambda: _mpris_call("Pause") or True, False)


def toggle() -> bool:
    return _safe(lambda: _mpris_call("PlayPause") or True, False)


def set_volume(percent: int) -> bool:
    """Set the PulseAudio/PipeWire sink-input level of the Spotify process (ANF-104)."""

    def _do() -> bool:
        out = subprocess.check_output(["pactl", "list", "sink-inputs", "short"], text=True)
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 5 and "spotify" in parts[4].lower():
                subprocess.check_call(["pactl", "set-sink-input-volume", parts[0], f"{max(0, min(100, percent))}%"])
                return True
        logger.warning("no spotify sink-input found")
        return False

    return _safe(_do, False)


def get_state() -> dict:
    def _do() -> dict:
        status = _mpris_call("org.mpris.MediaPlayer2.Player.PlaybackStatus")
        metadata = _mpris_call("org.mpris.MediaPlayer2.Player.Metadata")
        return {
            "playing": status == "Playing",
            "title": str(metadata.get("xesam:title", "")),
            "artist": str(metadata.get("xesam:artist", [""])[0]) if metadata.get("xesam:artist") else "",
        }

    return _safe(_do, {"playing": False, "title": None, "artist": None, "error": "unavailable"})
