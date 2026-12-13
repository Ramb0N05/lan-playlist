"""Windows playback control (ANF-103, ANF-104): SMTC/Media-Keys via SendInput, volume via pycaw."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# Media key VK codes
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_MEDIA_NEXT_TRACK = 0xB0




def _send_input_key(vk: int) -> bool:
    import ctypes
    from ctypes import wintypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("ki", KEYBDINPUT)]

    extra = ctypes.pointer(wintypes.ULONG(0))
    down = INPUT(1, KEYBDINPUT(vk, 0, 0, 0, extra))
    up = INPUT(1, KEYBDINPUT(vk, 0, 2, 0, extra))  # KEYEVENTF_KEYUP
    sent = ctypes.windll.user32.SendInput(2, ctypes.byref(down), ctypes.sizeof(INPUT)) + ctypes.windll.user32.SendInput(
        1, ctypes.byref(up), ctypes.sizeof(INPUT)
    )
    return sent == 2


def play() -> bool:
    return _send_input_key(VK_MEDIA_PLAY_PAUSE)


def pause() -> bool:
    return _send_input_key(VK_MEDIA_PLAY_PAUSE)


def toggle() -> bool:
    return play()


def next() -> bool:
    """D-103: skip via the media key VK_MEDIA_NEXT_TRACK (existing SendInput path)."""
    return _send_input_key(VK_MEDIA_NEXT_TRACK)


# D-103: set_shuffle/set_loop are intentionally NOT implemented here - the SMTC/
# media-key path exposes no client shuffle/loop control, so the listener answers
# ok:false with code "unsupported_platform" (D-028 pattern).


def open_uri(uri: str) -> bool:
    """MOD-370: no MPRIS on Windows - the listener hands the URI to the client
    process directly (best effort, opens the view); returns False so the
    fallback chain in the listener continues."""
    return False


def set_volume(percent: int) -> bool:
    """Set the OS mixer level of the Spotify process only (pycaw ISimpleAudioVolume, ANF-104)."""
    from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume

    sessions = AudioUtilities.GetProcessSessions()
    for session in sessions:
        process = session.Process
        if process and process.name().lower() == "spotify.exe":
            volume = session._ctl.QueryInterface(ISimpleAudioVolume)
            volume.SetMasterVolumeLevelScalar(max(0.0, min(1.0, percent / 100.0)), None)
            return True
    logger.warning("no spotify audio session found for volume change")
    return False


def set_device_volume(percent: int) -> bool:
    """MOD-310: set the volume of the default render endpoint (standard audio
    device) via pycaw: AudioUtilities.GetSpeakers() returns the default
    speakers device and its EndpointVolume is the IAudioEndpointVolume of that
    endpoint; SetMasterVolumeLevelScalar takes a 0.0..1.0 scalar.
    Source: pycaw README/API docs https://andremiras.github.io/pycaw/ and
    https://github.com/AndreMiras/pycaw"""
    from pycaw.pycaw import AudioUtilities

    try:
        device = AudioUtilities.GetSpeakers()
        volume = device.EndpointVolume
        volume.SetMasterVolumeLevelScalar(max(0.0, min(1.0, percent / 100.0)), None)
        return True
    except Exception as exc:
        logger.warning("set_device_volume failed: %s", exc)
        return False


def get_volume() -> dict:
    """MOD-350: read-only current volume (percent) of the Spotify process
    (pycaw ISimpleAudioVolume.GetMasterVolumeLevelScalar). Never sets anything."""
    try:
        from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume

        sessions = AudioUtilities.GetProcessSessions()
        for session in sessions:
            process = session.Process
            if process and process.name().lower() == "spotify.exe":
                volume = session._ctl.QueryInterface(ISimpleAudioVolume)
                return {"ok": True, "percent": max(0, min(100, round(volume.GetMasterVolumeLevelScalar() * 100)))}
        logger.warning("no spotify audio session found for get_volume")
        return {"ok": False, "error": {"code": "no_audio_session", "message": "Keine Spotify-Audiositzung gefunden"}}
    except Exception as exc:
        logger.warning("get_volume failed: %s", exc)
        return {"ok": False, "error": {"code": "command_failed", "message": "get_volume failed"}}


def get_device_volume() -> dict:
    """MOD-350: read-only current volume (percent) of the default render endpoint
    via pycaw: activate IAudioEndpointVolume on AudioUtilities.GetSpeakers() and
    call GetMasterVolumeLevelScalar (0.0..1.0 scalar). Never sets anything."""
    try:
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        device = AudioUtilities.GetSpeakers()
        interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        volume = interface.QueryInterface(IAudioEndpointVolume)
        return {"ok": True, "percent": max(0, min(100, round(volume.GetMasterVolumeLevelScalar() * 100)))}
    except Exception as exc:
        logger.warning("get_device_volume failed: %s", exc)
        return {"ok": False, "error": {"code": "command_failed", "message": "get_device_volume failed"}}


def get_state() -> dict:
    """Read playback metadata via SMTC (available after first playback).

    D-102: the SMTC path exposes no shuffle/loop state, so `shuffle` and `loop`
    are always null on Windows (documented limitation; the Web API source still
    provides both values on the monitoring page)."""
    try:
        from winsdk.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as SMTC

        manager = SMTC.request_async().get()
        session = manager.get_current_session()
        if session is None:
            return {"playing": False, "title": None, "artist": None, "position_ms": None, "duration_ms": None, "shuffle": None, "loop": None}
        info = session.get_media_properties_async().get()
        timeline = session.get_timeline_properties_async().get()
        duration_ms = None
        try:
            # MOD-353: total duration from the SMTC timeline end time when available
            end = timeline.end_time
            start = timeline.start_time
            if end is not None and start is not None:
                duration_ms = max(0, int((end - start).total_seconds() * 1000))
        except Exception:
            duration_ms = None
        return {
            "playing": session.get_playback_info().playback_status == 4,  # Playing
            "title": info.title,
            "artist": info.artist,
            "position_ms": int(timeline.position.total_seconds() * 1000),
            "duration_ms": duration_ms,
            "shuffle": None,  # D-102: not exposed via SMTC
            "loop": None,
        }
    except Exception as exc:
        logger.warning("SMTC read failed: %s", exc)
        return {"playing": False, "title": None, "artist": None, "position_ms": None, "duration_ms": None, "shuffle": None, "loop": None}
