"""Linux audio devices (ANF-105): pactl sinks, set-default-sink, move-sink-input."""

from __future__ import annotations

import logging
import subprocess

logger = logging.getLogger(__name__)


def _pactl(*args: str) -> str:
    return subprocess.check_output(["pactl", *args], text=True)


def _safe(fn, fallback):
    try:
        return fn()
    except Exception as exc:
        logger.warning("pactl call failed: %s", exc)
        return fallback


def list_devices() -> list[dict]:
    """pactl list short sinks with the current default sink marked. Never raises:
    without PulseAudio/PipeWire an empty list is returned."""

    def _do() -> list[dict]:
        devices: list[dict] = []
        default = ""
        try:
            default = _pactl("get-default-sink").strip()
        except Exception:
            pass
        for line in _pactl("list", "short", "sinks").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                devices.append({"id": parts[0], "name": parts[1], "is_default": parts[1] == default})
        return devices

    return _safe(_do, [])


def set_default_device(device_name: str) -> bool:
    """Set default sink and move running spotify streams (ANF-105). Never raises."""

    def _do() -> bool:
        _pactl("set-default-sink", device_name)
        try:
            out = _pactl("list", "short", "sink-inputs")
            for line in out.splitlines():
                parts = line.split("\t")
                if len(parts) >= 5 and "spotify" in parts[4].lower():
                    subprocess.check_call(["pactl", "move-sink-input", parts[0], device_name])
        except Exception as exc:
            logger.warning("moving spotify sink-input failed: %s", exc)
        return True

    return _safe(_do, False)
