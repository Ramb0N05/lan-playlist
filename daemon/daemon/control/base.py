"""Platform-independent control interface (ANF-100).

Platform selection happens via sys.platform in main.py; the logic itself is
not duplicated per platform.
"""

from __future__ import annotations

from typing import Protocol


class PlaybackControl(Protocol):
    def play(self) -> bool: ...
    def pause(self) -> bool: ...
    def toggle(self) -> bool: ...
    def set_volume(self, percent: int) -> bool: ...
    def set_spotify_volume(self, percent: int) -> bool: ...
    def get_state(self) -> dict: ...


# MOD-020: True when the platform has a documented mechanism for the
# client-internal Spotify volume (distinct from the OS mixer axis)
SPOTIFY_VOLUME_SUPPORTED: bool = False


class DeviceControl(Protocol):
    def list_devices(self) -> list[dict]: ...
    def set_default_device(self, device_id: str) -> bool: ...
