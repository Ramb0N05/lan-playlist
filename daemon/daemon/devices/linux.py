"""Linux audio devices (ANF-105): pactl sinks, set-default-sink, move-sink-input."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

# D-596: damping factor for the alsa-ring-buffer latency fallback (c) in
# _estimate_sink_latency. The raw ring-buffer time (period-size*period-num/rate,
# e.g. 682.67 ms) systematically OVERESTIMATES the effective latency - measured once
# against the pactl-latency transient (source a) on a calibration sink, the ratio
# pactl-latency / alsa-ring-buffer settles at 0.5, so the fallback is damped by this
# fixed factor; the measured value is cached once in the daemon state file
# (latency_state.json) and can be overridden via the TOML config key
# alsa_ring_buffer_latency_factor, handed in through the setter below (D-621: no env).
DEFAULT_ALSA_RING_BUFFER_LATENCY_FACTOR = 0.5
MIN_ALSA_RING_BUFFER_LATENCY_FACTOR = 0.05
MAX_ALSA_RING_BUFFER_LATENCY_FACTOR = 1.0

_alsa_factor_override: float | None = None


def set_alsa_ring_buffer_latency_factor(factor) -> None:
    """D-621: explicit override from the TOML config (called by main.py); None clears it."""
    global _alsa_factor_override
    if factor is None or str(factor) == "":
        _alsa_factor_override = None
        return
    _alsa_factor_override = _clamp_factor(factor)


def _clamp_factor(value) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return DEFAULT_ALSA_RING_BUFFER_LATENCY_FACTOR
    return min(MAX_ALSA_RING_BUFFER_LATENCY_FACTOR, max(MIN_ALSA_RING_BUFFER_LATENCY_FACTOR, f))


def _latency_state_file() -> Path:
    """D-596: daemon state file for the cached latency calibration
    ($XDG_STATE_HOME/lan-playlist-daemon/latency_state.json, else
    ~/.local/state/lan-playlist-daemon/latency_state.json)."""
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "lan-playlist-daemon" / "latency_state.json"


def load_cached_alsa_factor() -> float | None:
    """D-596: the cached measured alsa-ring-buffer factor from the state file
    (None when absent/unreadable - the caller falls back to the default)."""
    try:
        data = json.loads(_latency_state_file().read_text(encoding="utf-8"))
        return _clamp_factor(data.get("alsa_ring_buffer_latency_factor"))
    except Exception:
        return None


def save_cached_alsa_factor(factor: float, method: str) -> None:
    """D-596: persist the measured factor once (best effort - a failing state dir
    only logs a WARNING, the default factor still applies)."""
    try:
        import datetime as _dt

        path = _latency_state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "alsa_ring_buffer_latency_factor": _clamp_factor(factor),
                    "measured_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                    "method": method,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.warning("could not write latency state file: %s", exc)


def _alsa_factor() -> float:
    """D-596 + D-621: resolution order of the damping factor - explicit override
    from the TOML config (set via set_alsa_ring_buffer_latency_factor by main.py) ->
    cached measured value in the state file -> DEFAULT (0.5, calibrated)."""
    if _alsa_factor_override is not None:
        return _alsa_factor_override
    cached = load_cached_alsa_factor()
    if cached is not None:
        return cached
    return DEFAULT_ALSA_RING_BUFFER_LATENCY_FACTOR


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
        devices.append({
            "id": name,
            "name": display,
            "is_default": False,
            "_sink_name": name,
            # D-538: raw latency fields of the sink block, stripped again in list_devices()
            "_latency_usec": current.get("_latency_usec"),
            "_rate_hz": current.get("_rate_hz"),
            "_node_max_latency": current.get("node.max-latency"),
            "_period_size": current.get("api.alsa.period-size"),
            "_period_num": current.get("api.alsa.period-num"),
        })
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
        # D-538: "Latency: 123456 usec" (real value under PulseAudio; PipeWire's
        # pactl shim reports 0 usec - not a real measurement) and the sample rate
        m = re.match(r"Latency:\s*(\d+)\s*usec", stripped)
        if m:
            current["_latency_usec"] = int(m.group(1))
            continue
        m = re.match(r"Sample Specification:\s*\S+\s+\d+ch\s+(\d+)Hz", stripped)
        if m:
            current["_rate_hz"] = int(m.group(1))
            continue
        if in_properties:
            m = re.match(r'([a-z0-9_.-]+)\s*=\s*"([^"]*)"', stripped)  # D-538: keys may contain hyphens (node.max-latency)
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
            for key in ("_sink_name", "_latency_usec", "_rate_hz", "_node_max_latency", "_period_size", "_period_num"):
                d.pop(key, None)  # D-538: internal latency fields never leave list_devices()
        return devices

    return _safe(_do, [])


def _estimate_sink_latency(sink: dict) -> dict:
    """D-538: latency estimate of one parsed sink block, verbindliche Praezedenz:
    (a) Latency-Feld > 0 usec (echter Wert unter PulseAudio) -> usec / 1000,
        source "pactl-latency";
    (b) sonst Property node.max-latency der Form "F/R" -> F / R * 1000,
        source "node.max-latency" (PipeWire: typischerweise die halbe Ringpuffer-
        Zeit des Sinks);
    (c) sonst api.alsa.period-size * api.alsa.period-num / Rate der Sample
        Specification * 1000 (ALSA-Ringpuffer) * ALSA_RING_BUFFER_LATENCY_FACTOR
        (D-596: abgedaempft - die Ringpuffer-Zeit ueberschaetzt die effektive Latenz;
        Faktor 0.5 gegen den pactl-latency-Kalibrierungs-Transient gemessen, gecacht
        in der State-Datei, siehe _alsa_factor), source "alsa-ring-buffer";
    (d) sonst estimate 0, source "none".
    D-596: wird Quelle (a) (pactl-latency, echter Messwert) UND der Ringpuffer (c)
    berechenbar, wird der Faktor einmalig als Verhaeltnis a/c gemessen, in der
    State-Datei gecacht und geloggt (Transient-Messung, siehe default_output_latency)."""
    details = {
        "latency_usec": sink.get("_latency_usec"),
        "node.max-latency": sink.get("_node_max_latency"),
        "api.alsa.period-size": sink.get("_period_size"),
        "api.alsa.period-num": sink.get("_period_num"),
        "rate_hz": sink.get("_rate_hz"),
    }
    latency_usec = sink.get("_latency_usec") or 0
    if latency_usec > 0:
        return {"estimate_ms": latency_usec / 1000.0, "source": "pactl-latency", "details": details}
    m = re.match(r"^\s*(\d+)\s*/\s*(\d+)\s*$", str(sink.get("_node_max_latency") or ""))
    if m and int(m.group(2)) > 0:
        return {"estimate_ms": int(m.group(1)) / int(m.group(2)) * 1000.0, "source": "node.max-latency", "details": details}
    try:
        period_size = int(sink.get("_period_size"))
        period_num = int(sink.get("_period_num"))
        rate = int(sink.get("_rate_hz") or 0)
    except (TypeError, ValueError):
        period_size = period_num = rate = 0
    if period_size > 0 and period_num > 0 and rate > 0:
        raw_ms = period_size * period_num / rate * 1000.0
        factor = _alsa_factor()  # D-596: damped fallback
        return {
            "estimate_ms": raw_ms * factor,
            "source": "alsa-ring-buffer",
            "details": {**details, "raw_ms": raw_ms, "factor": factor},
        }
    return {"estimate_ms": 0.0, "source": "none", "details": details}


def _measure_alsa_factor(pactl_latency_ms: float, sink: dict) -> None:
    """D-596: one-time calibration-transient measurement - when the pactl Latency
    field (a real measurement, source "pactl-latency") and the raw ALSA ring buffer
    are both available, factor = pactl_latency_ms / ring_raw_ms (clamped); cached in
    the state file so later runs reuse it. Best effort, never raises."""
    if _alsa_factor_override is not None or load_cached_alsa_factor() is not None:
        return  # explicit override or already measured -> no re-measurement
    try:
        period_size = int(sink.get("_period_size"))
        period_num = int(sink.get("_period_num"))
        rate = int(sink.get("_rate_hz") or 0)
    except (TypeError, ValueError):
        return
    if period_size <= 0 or period_num <= 0 or rate <= 0 or pactl_latency_ms <= 0:
        return
    raw_ms = period_size * period_num / rate * 1000.0
    factor = _clamp_factor(pactl_latency_ms / raw_ms)
    save_cached_alsa_factor(factor, "pactl-latency / alsa-ring-buffer (calibration transient)")
    logger.info(
        "alsa-ring-buffer latency factor measured: %.3f (pactl_latency_ms=%.2f / ring_raw_ms=%.2f) - cached in %s",
        factor, pactl_latency_ms, raw_ms, _latency_state_file(),
    )


def default_output_latency() -> dict | None:
    """D-538: latency estimate of the CURRENT default output sink, from the
    `pactl list sinks` block of `pactl get-default-sink`. Returns
    {"sink", "estimate_ms", "source", "details"} or None on any failure
    (never raises - defined None state, see _safe)."""

    def _do() -> dict:
        default = _pactl("get-default-sink").strip()
        sinks = _parse_sinks(_pactl("list", "sinks"))
        block = next((s for s in sinks if s.get("_sink_name") == default), None)
        if block is None and sinks:
            block = sinks[0]
        sink_name = block.get("_sink_name") if block else (default or None)
        est = _estimate_sink_latency(block) if block else {"estimate_ms": 0.0, "source": "none", "details": {}}
        if block is not None and est["source"] == "pactl-latency":
            # D-596: one-time calibration-transient measurement of the alsa-ring-buffer
            # damping factor (real pactl latency vs raw ring-buffer time)
            _measure_alsa_factor(est["estimate_ms"], block)
        return {"sink": sink_name, "estimate_ms": est["estimate_ms"], "source": est["source"], "details": est["details"]}

    return _safe(_do, None)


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
