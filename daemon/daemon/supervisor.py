"""Spotify client process supervision (ANF-101, ANF-102).

Uses psutil to detect the client process and can (re)start it with a
spotify:playlist:{id} URI. Platform-independent logic; only process
enumeration and launch are OS-agnostic via psutil/subprocess.
"""

from __future__ import annotations

import logging
import subprocess

import psutil

logger = logging.getLogger(__name__)

SPOTIFY_PROCESS_NAMES = {"spotify.exe", "spotify"}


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
    """Start the Spotify client, optionally directly on a playlist URI (ANF-102)."""
    if not executable_path:
        logger.error("no spotify executable path configured")
        return False
    args = [executable_path]
    if playlist_uri:
        args.append(playlist_uri)
    try:
        subprocess.Popen(args, close_fds=True)
        logger.info("started spotify client: %s", args)
        return True
    except OSError as exc:
        logger.error("failed to start spotify client: %s", exc)
        return False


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
