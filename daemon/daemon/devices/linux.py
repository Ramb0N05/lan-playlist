"""Linux audio devices (ANF-105): pactl sinks, set-default-sink, move-sink-input."""

from __future__ import annotations

import logging
import re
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


def _parse_sinks(full_output: str) -> list[dict]:
    """MOD-330: parse the full `pactl list sinks` output block-wise. Each sink
    block starts with "Sink #<index>" and carries "Name:" plus a Properties
    section with device.product.name / device.profile.description /
    device.description (standard PulseAudio device properties, also present
    under PipeWire's pulse server). Display name template:
    "{device.product.name} {device.profile.description}"; if either property
    is missing the chain falls back to device.description, then the sink name.
    The id is the stable sink name (not the volatile index) - pactl
    set-default-sink accepts the symbolic name."""
    devices: list[dict] = []
    current: dict | None = None
    in_properties = False

    def _flush() -> None:
        nonlocal current
        if current is None:
            return
        name = current.get("name", "")
        product = current.get("device.product.name")
        profile = current.get("device.profile.description")
        if product and profile:
            display = f"{product} {profile}"
        elif current.get("device.description"):
            display = current["device.description"]
        else:
            display = name
        devices.append({"id": name, "name": display, "is_default": False, "_sink_name": name})
        current = None

    for line in full_output.splitlines():
        if line.startswith("Sink #"):
            _flush()
            current = {}
            in_properties = False
            continue
        if current is None:
            continue
        stripped = line.strip()
        if stripped == "Properties:":
            in_properties = True
            continue
        if in_properties and stripped and " = " not in stripped:
            # property lines always look like `key = "value"`; anything else ends the section
            in_properties = False
        m = re.match(r"Name:\s*(.+)$", stripped)
        if m:
            current["name"] = m.group(1).strip()
            continue
        if in_properties:
            m = re.match(r'([a-z0-9_.]+)\s*=\s*"([^"]*)"', stripped)
            if m:
                current[m.group(1)] = m.group(2)
    _flush()
    return devices


def list_devices() -> list[dict]:
    """Full `pactl list sinks` parse: id = stable sink name, name = friendly
    display name, is_default from `pactl get-default-sink`. Never raises:
    without PulseAudio/PipeWire an empty list is returned.
    Sources: pactl(1) list/get-default-sink/set-default-sink
    https://man.archlinux.org/man/pactl.1 ; PipeWire pactl compatibility
    https://docs.pipewire.org/page_module_protocol_pulse.html"""

    def _do() -> list[dict]:
        default = ""
        try:
            default = _pactl("get-default-sink").strip()
        except Exception:
            pass
        devices = _parse_sinks(_pactl("list", "sinks"))
        for d in devices:
            d["is_default"] = d["_sink_name"] == default
            del d["_sink_name"]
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
