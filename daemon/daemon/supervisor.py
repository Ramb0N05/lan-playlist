"""Spotify client process supervision (ANF-101, ANF-102).

Uses psutil to detect the client process and can (re)start it with a
spotify:playlist:{id} URI. Platform-independent logic; only process
enumeration and launch are OS-agnostic via psutil/subprocess.
"""

from __future__ import annotations

import logging
import subprocess

import psutil

from . import session

logger = logging.getLogger(__name__)

SPOTIFY_PROCESS_NAMES = {"spotify.exe", "spotify"}

# MOD-050: set by start_client when no active graphical session exists
last_start_error: str | None = None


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
    if spotify_running():
        return "running"
    if config.restart_on_exit:
        logger.warning("spotify client not running; restart_on_exit=1 -> restarting (ANF-101)")
        start_client(config.spotify_executable_path)
        return "restarted"
    return "stopped"
