"""Linux playback control (ANF-103, ANF-104): MPRIS via pydbus, volume via pactl sink-input (ANF-104).

MPRIS volume is broken in the Spotify Linux client and must NOT be used;
the OS mixer axis is pactl.
"""

from __future__ import annotations

import logging
import subprocess

logger = logging.getLogger(__name__)

MPRIS_NAME = "org.mpris.MediaPlayer2.spotify"


def _mpris_call(method: str, *args) -> object:
    from pydbus import SessionBus

    bus = SessionBus()
    proxy = bus.get(MPRIS_NAME)
    return getattr(proxy, method)(*args)


def play() -> bool:
    try:
        _mpris_call("Play")
        return True
    except Exception as exc:
        logger.warning("MPRIS play failed: %s", exc)
        return False


def pause() -> bool:
    try:
        _mpris_call("Pause")
        return True
    except Exception as exc:
        logger.warning("MPRIS pause failed: %s", exc)
        return False


def toggle() -> bool:
    try:
        _mpris_call("PlayPause")
        return True
    except Exception as exc:
        logger.warning("MPRIS playpause failed: %s", exc)
        return False


def set_volume(percent: int) -> bool:
    """Set the PulseAudio/PipeWire sink-input level of the Spotify process (ANF-104)."""
    try:
        # find spotify sink-input
        out = subprocess.check_output(["pactl", "list", "sink-inputs", "short"], text=True)
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 5 and "spotify" in parts[4].lower():
                sink_input = parts[0]
                subprocess.check_call(["pactl", "set-sink-input-volume", sink_input, f"{max(0, min(100, percent))}%"])
                return True
        logger.warning("no spotify sink-input found")
        return False
    except Exception as exc:
        logger.warning("pactl volume failed: %s", exc)
        return False


def get_state() -> dict:
    try:
        status = _mpris_call("org.mpris.MediaPlayer2.Player.PlaybackStatus")
        metadata = _mpris_call("org.mpris.MediaPlayer2.Player.Metadata")
        return {
            "playing": status == "Playing",
            "title": str(metadata.get("xesam:title", "")),
            "artist": str(metadata.get("xesam:artist", [""])[0]) if metadata.get("xesam:artist") else "",
        }
    except Exception as exc:
        logger.warning("MPRIS state read failed: %s", exc)
        return {"playing": False, "title": None, "artist": None}
