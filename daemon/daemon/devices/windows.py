"""Windows audio device enumeration and default device (ANF-105).

Enumeration via pycaw (EDataFlow.eRender, DEVICE_STATE.ACTIVE); setting the
default endpoint via the established IPolicyConfig COM interface
(CLSID_PolicyConfig -> IPolicyConfig::SetDefaultEndpoint).
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

CLSID_POLICY_CONFIG = "{870af99c-171d-4f9e-af7d-e63df40c2bc9}"


def list_devices() -> list[dict]:
    """Enumerate active render devices, marking the current default."""
    from pycaw.pycaw import AudioUtilities, DEVICE_STATE

    default_id = None
    try:
        default_id = AudioUtilities.GetSpeakers().GetId()
    except Exception:
        pass
    devices: list[dict] = []
    enumerator = AudioUtilities.CreateDeviceEnumerator()
    from pycaw.constants import EDataFlow

    collection = enumerator.EnumAudioEndpoints(EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value)
    for i in range(collection.GetCount()):
        dev = collection.Item(i)
        devices.append({"id": dev.GetId(), "name": dev.FriendlyName, "is_default": dev.GetId() == default_id})
    return devices


def set_default_device(device_id: str) -> bool:
    """Set the default render endpoint via IPolicyConfig::SetDefaultEndpoint (ANF-105)."""
    import comtypes.client
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import IPolicyConfig
    from pycaw.constants import ERole

    try:
        policy = comtypes.client.CreateObject(CLSID_POLICY_CONFIG)
        policy = policy.QueryInterface(IPolicyConfig)
        policy.SetDefaultEndpoint(device_id, ERole.eMultimedia.value)
        return True
    except Exception as exc:
        logger.error("SetDefaultEndpoint failed: %s", exc)
        return False


def default_output_latency(query=None) -> dict | None:
    """D-538: latency estimate of the current default output device via sounddevice
    (lazy import - the module must never be imported on headless CI, S-03):
    `sd.default.device[1]` selects the default render device and
    `sd.query_devices(device).defaultHighOutputLatency` (seconds) gives the estimate.
    `query` is injectable for tests and returns
    {"device", "name", "default_high_output_latency_s"} - with it, sounddevice is
    never touched. Returns {"sink", "estimate_ms", "source", "details"} or None on
    any failure (never raises - defined None state)."""

    def _default_query() -> dict:
        import sounddevice as sd  # lazy: headless CI never imports this (S-03)

        device = sd.default.device[1]
        if device is None:
            return {"device": None, "name": None, "default_high_output_latency_s": 0.0}
        info = sd.query_devices(device)
        return {
            "device": device,
            "name": info.get("name"),
            "default_high_output_latency_s": float(info.get("defaultHighOutputLatency") or 0.0),
        }

    q = query or _default_query
    try:
        res = q() or {}
    except Exception as exc:
        logger.warning("default output latency query failed: %s", exc)
        return None
    try:
        latency_s = float(res.get("default_high_output_latency_s") or 0.0)
    except (TypeError, ValueError):
        latency_s = 0.0
    device = res.get("device")
    name = res.get("name") or (f"device#{device}" if device is not None else None)
    return {
        "sink": name,
        "estimate_ms": max(0.0, latency_s) * 1000.0,
        "source": "sounddevice-default-high-output-latency",
        "details": {"device": device, "default_high_output_latency_s": latency_s},
    }
