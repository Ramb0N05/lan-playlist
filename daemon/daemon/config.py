"""Daemon configuration (ANF-108): minimal, from environment or .env.

Required: DAEMON_APP_URL, DAEMON_DEVICE_TOKEN. Optional:
DAEMON_SPOTIFY_EXECUTABLE_PATH, DAEMON_RESTART_ON_EXIT, DAEMON_LISTENER_PORT,
DAEMON_HEARTBEAT_INTERVAL_SEC.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

REQUIRED_KEYS = ("DAEMON_APP_URL", "DAEMON_DEVICE_TOKEN")


def _fail(message: str) -> None:
    # NFR-009: startup errors are clearly red and in English
    print(f"\033[91m[daemon] ERROR: {message}\033[0m", file=sys.stderr)
    raise SystemExit(2)


@dataclass
class DaemonConfig:
    app_url: str
    device_token: str
    spotify_executable_path: str
    restart_on_exit: bool
    listener_port: int
    heartbeat_interval_sec: int = 30  # NFR-006

    @classmethod
    def from_env(cls) -> "DaemonConfig":
        missing = [k for k in REQUIRED_KEYS if not os.environ.get(k)]
        if missing:
            _fail(f"missing required environment variables: {', '.join(missing)} (ANF-108)")
        return cls(
            app_url=os.environ["DAEMON_APP_URL"].rstrip("/"),
            device_token=os.environ["DAEMON_DEVICE_TOKEN"],
            spotify_executable_path=os.environ.get("DAEMON_SPOTIFY_EXECUTABLE_PATH", ""),
            restart_on_exit=os.environ.get("DAEMON_RESTART_ON_EXIT", "1") == "1",
            listener_port=int(os.environ.get("DAEMON_LISTENER_PORT", "9753")),
            heartbeat_interval_sec=int(os.environ.get("DAEMON_HEARTBEAT_INTERVAL_SEC", "30")),
        )
