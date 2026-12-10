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
