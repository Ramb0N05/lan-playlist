"""Spotify client process supervision (ANF-101, ANF-102).

Uses psutil to detect the client process and can (re)start it with a
spotify:playlist:{id} URI. Platform-independent logic; only process
enumeration and launch are OS-agnostic via psutil/subprocess.
"""

from __future__ import annotations

import logging
import subprocess
import time

import psutil

from . import session

logger = logging.getLogger(__name__)

SPOTIFY_PROCESS_NAMES = {"spotify.exe", "spotify"}

# MOD-050: set by start_client when no active graphical session exists
last_start_error: str | None = None

# MOD-110: restart-loop throttle. A start chain whose client dies immediately
# (or fails with the same error code) twice in a row is not retried for
# RESTART_THROTTLE_SEC; the heartbeat then carries "start_throttled".
RESTART_THROTTLE_SEC = 60
_throttle = {"until": 0.0, "error": None, "count": 0}
_last_start_ok_at: float | None = None


def _reset_throttle() -> None:
    _throttle["until"] = 0.0
    _throttle["error"] = None
    _throttle["count"] = 0


def spotify_running() -> bool:
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name in SPOTIFY_PROCESS_NAMES:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def start_client(executable_path: str, playlist_uri: str | None = None) -> bool:
    """Start the Spotify client visibly in the active graphical session,
    optionally directly on a playlist URI (ANF-102, MOD-050). Without an active
    graphical session no start attempt is made and last_start_error is set."""
    global last_start_error
    last_start_error = None
    if not executable_path:
        logger.error("no spotify executable path configured")
        return False
    args = [executable_path]
    if playlist_uri:
        args.append(playlist_uri)
    error = session.start_gui_in_active_session(args)
    if error is not None:
        if error == "no_active_session":
            logger.warning("no active graphical session; not starting the spotify client (MOD-050)")
        else:
            logger.error("failed to start spotify client in the active session: %s", error)
        last_start_error = error
        return False
    logger.info("started spotify client in the active graphical session: %s", args)
    return True


def restart_client(executable_path: str, playlist_uri: str | None = None) -> bool:
    """Kill a running client and start it again."""
    for proc in psutil.process_iter(["name", "pid"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name in SPOTIFY_PROCESS_NAMES:
                proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return start_client(executable_path, playlist_uri)


def supervise_tick(config) -> str:
    """One supervision cycle; returns the process status string for the heartbeat."""
    global _last_start_ok_at
    if spotify_running():
        _reset_throttle()
        _last_start_ok_at = None
        return "running"
    now = time.monotonic()
    if now < _throttle["until"]:
        return "start_throttled"  # MOD-110: throttled crash loop, no immediate restart attempt
    if not config.restart_on_exit:
        return "stopped"
    if _last_start_ok_at is not None:
        # the client was started but is already dead again -> crashed start chain
        _last_start_ok_at = None
        _throttle["error"] = "client_exited"
        _throttle["count"] += 1
        if _throttle["count"] >= 2:
            _throttle["until"] = now + RESTART_THROTTLE_SEC
            logger.error("spotify client died right after start twice in a row; throttling restarts for %s s", RESTART_THROTTLE_SEC)
            return "start_throttled"
    logger.warning("spotify client not running; restart_on_exit=1 -> restarting (ANF-101)")
    if start_client(config.spotify_executable_path):
        _last_start_ok_at = now
        return "restarted"
    err = last_start_error or "start_failed"
    if err == _throttle["error"]:
        _throttle["count"] += 1
    else:
        _throttle["error"] = err
        _throttle["count"] = 1
    if _throttle["count"] >= 2:
        _throttle["until"] = now + RESTART_THROTTLE_SEC
        logger.error("spotify client start failed twice with '%s'; throttling restarts for %s s", err, RESTART_THROTTLE_SEC)
        return "start_throttled"
    return "start_failed"
