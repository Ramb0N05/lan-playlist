"""Windows playback control (ANF-103, ANF-104): SMTC/Media-Keys via SendInput, volume via pycaw."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# Media key VK codes
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_MEDIA_NEXT_TRACK = 0xB0

# MOD-020: on Windows the Spotify desktop app's own volume is its CoreAudio
# per-app session volume (ISimpleAudioVolume of spotify.exe), so the
# client-internal axis is supported here
SPOTIFY_VOLUME_SUPPORTED = True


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


def set_spotify_volume(percent: int) -> bool:
    """MOD-020: set the client-internal Spotify volume via the per-app CoreAudio
    session volume of spotify.exe (ISimpleAudioVolume), the same control the
    in-app volume slider drives on the Windows desktop client."""
    from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume

    sessions = AudioUtilities.GetProcessSessions()
    for session in sessions:
        process = session.Process
        if process and process.name().lower() == "spotify.exe":
            volume = session._ctl.QueryInterface(ISimpleAudioVolume)
            volume.SetMasterVolumeLevelScalar(max(0.0, min(1.0, percent / 100.0)), None)
            return True
    logger.warning("no spotify audio session found for spotify_volume")
    return False


def get_state() -> dict:
    """Read playback metadata via SMTC (available after first playback)."""
    try:
        from winsdk.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as SMTC

        manager = SMTC.request_async().get()
        session = manager.get_current_session()
        if session is None:
            return {"playing": False, "title": None, "artist": None}
        info = session.get_media_properties_async().get()
        timeline = session.get_timeline_properties_async().get()
        return {
            "playing": session.get_playback_info().playback_status == 4,  # Playing
            "title": info.title,
            "artist": info.artist,
            "position_ms": int(timeline.position.total_seconds() * 1000),
        }
    except Exception as exc:
        logger.warning("SMTC read failed: %s", exc)
        return {"playing": False, "title": None, "artist": None}
