"""Spotify client process supervision (ANF-101, ANF-102).

Uses psutil to detect the client process and can (re)start it with a
spotify:playlist:{id} URI. Platform-independent logic; only process
enumeration and launch are OS-agnostic via psutil/subprocess.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time

import psutil

from . import session

logger = logging.getLogger(__name__)

SPOTIFY_PROCESS_NAMES = {"spotify.exe", "spotify"}

# MOD-050: set by start_client when no active graphical session exists
last_start_error: str | None = None

# MOD-360: throttled diagnostic line when a running client is not recognized
_DIAG_LOG_INTERVAL_SEC = 60.0
_last_diag_log_at: float = -_DIAG_LOG_INTERVAL_SEC

# MOD-372: throttled line naming the stage that detected the client ("psutil"/"ps")
_last_detect_log_at: float = -_DIAG_LOG_INTERVAL_SEC


def _basename(path: str) -> str:
    """Basename that also understands Windows-style separators on any platform."""
    return os.path.basename(path.replace("\\", "/")).lower()


def _candidate_basenames(executable_path: str | None) -> set[str]:
    """MOD-360: process-name candidates - the well-known client names plus the
    basename of the configured executable path (covers wrappers like
    spotify-launcher, snap/flatpak paths whose comm differs)."""
    names = set(SPOTIFY_PROCESS_NAMES)
    if executable_path:
        base = _basename(executable_path.strip().strip('"'))
        if base:
            names.add(base)
    return names


def _matches(proc_info: dict, candidates: set[str]) -> bool:
    name = (proc_info.get("name") or "").lower()
    if name in candidates:
        return True
    exe = proc_info.get("exe") or ""
    if exe and _basename(exe) in candidates:
        return True
    cmdline = proc_info.get("cmdline") or []
    if cmdline and cmdline[0] and _basename(str(cmdline[0])) in candidates:
        return True
    return False


def _observed_process_summary() -> str:
    """MOD-373: bounded diagnostic summary - the daemon log must never contain the
    list of all running processes. Only the total count of observed processes and
    the count of those whose name/exe/cmdline contains "spotify" are reported; no
    other process names are ever logged."""
    total = 0
    spotify_hits = 0
    for proc in psutil.process_iter(["name", "exe", "cmdline"]):
        try:
            total += 1
            name = (proc.info.get("name") or "").lower()
            exe = (proc.info.get("exe") or "").lower()
            cmdline = " ".join(str(c) for c in (proc.info.get("cmdline") or [])).lower()
            if "spotify" in name or "spotify" in exe or "spotify" in cmdline:
                spotify_hits += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return f"total={total}, spotify-name-hits={spotify_hits}"


# MOD-372: ps-based fallback stage. Field report: with the client running as
# /opt/spotify/spotify, psutil-based matching missed it while `ps -ax` showed the
# process reliably. Raw ps output is never logged - only the detecting stage name.
_PS_TIMEOUT_SEC = 5
_PS_ROW_RE = re.compile(r"^\s*(\d+)\s+(\S+)\s+(\S+)")


def _ps_rows() -> list[tuple[int, str, str]]:
    """Rows (pid, comm, args0) of `ps -ax -o pid=,comm=,args=`; empty on any error."""
    try:
        proc = subprocess.run(["ps", "-ax", "-o", "pid=,comm=,args="], capture_output=True, text=True, timeout=_PS_TIMEOUT_SEC)
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    rows: list[tuple[int, str, str]] = []
    for line in (proc.stdout or "").splitlines():
        m = _PS_ROW_RE.match(line)
        if m:
            rows.append((int(m.group(1)), m.group(2), m.group(3)))
    return rows


def _ps_row_matches(comm: str, args0: str, candidates: set[str]) -> bool:
    if comm.lower() in candidates:
        return True
    if args0:
        if _basename(args0) in candidates:
            return True
        if "spotify" in args0.lower():
            return True
    return False


def _find_client(executable_path: str | None) -> tuple[str | None, list, list[int]]:
    """Combined matcher: (detecting stage, matched psutil procs, matched ps pids).
    Stage is "psutil" or "ps" when the client was found, else None."""
    candidates = _candidate_basenames(executable_path)
    procs = []
    for proc in psutil.process_iter(["name", "exe", "cmdline"]):
        try:
            if _matches(proc.info, candidates):
                procs.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if procs:
        return "psutil", procs, []
    pids = [pid for pid, comm, args0 in _ps_rows() if _ps_row_matches(comm, args0, candidates)]
    if pids:
        return "ps", [], pids
    return None, [], []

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


def spotify_running(executable_path: str | None = None) -> bool:
    """MOD-360/MOD-372: reliable detection of a running client - psutil match on
    process name, exe basename or cmdline[0] basename against the well-known
    names plus the configured spotify_executable_path; on a psutil miss a ps
    fallback stage (`ps -ax -o pid=,comm=,args=`) matches comm, args[0] basename
    and a case-insensitive "spotify" substring on args[0] (covers /opt/spotify/spotify).
    The detecting stage is logged throttled; when nothing matches, a throttled
    diagnostic line is written."""
    global _last_diag_log_at, _last_detect_log_at
    stage, _, _ = _find_client(executable_path)
    now = time.monotonic()
    if stage is not None:
        if now - _last_detect_log_at >= _DIAG_LOG_INTERVAL_SEC:
            _last_detect_log_at = now
            logger.info("spotify client detected via %s", stage)
        return True
    if now - _last_diag_log_at >= _DIAG_LOG_INTERVAL_SEC:
        _last_diag_log_at = now
        logger.warning(
            "spotify client not recognized (match candidates: %s); observed processes: %s",
            ", ".join(sorted(_candidate_basenames(executable_path))),
            _observed_process_summary(),
        )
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
    """Kill a running client via the same combined matcher as spotify_running
    (psutil procs and ps-fallback pids) and start it again."""
    _, procs, ps_pids = _find_client(executable_path)
    for proc in procs:
        try:
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    for pid in ps_pids:
        try:
            psutil.Process(pid).kill()
        except Exception:
            continue
    return start_client(executable_path, playlist_uri)


def supervise_tick(config) -> str:
    """One supervision cycle; returns the process status string for the heartbeat."""
    global _last_start_ok_at
    if spotify_running(getattr(config, "spotify_executable_path", None)):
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
