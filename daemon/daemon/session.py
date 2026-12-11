"""Active graphical session detection and session-scoped process start (MOD-050).

A daemon started as a system service has no session environment, so a plain
subprocess.Popen starts the Spotify client without a visible window.

Linux: systemd-logind tracks the active session of seat0; `loginctl
show-session` reports Type/Display/RuntimePath for it. The child gets
DISPLAY (X11), WAYLAND_DISPLAY (Wayland), XDG_RUNTIME_DIR and
DBUS_SESSION_BUS_ADDRESS so it opens in the active graphical session.
Sources: org.freedesktop.login1(5) (loginctl list-sessions/show-session,
Display = primary UI display, RuntimePath = $XDG_RUNTIME_DIR) and the
systemd user-instance docs (user@.service per logged-in user).

Windows: services run in Session 0 (Session 0 isolation) and cannot show UI
in the interactive session. The documented way is
WTSGetActiveConsoleSessionId -> WTSQueryUserToken -> SetTokenInformation
(TokenSessionId) -> CreateProcessAsUserW. Sources: Microsoft Learn
"Interactive Services" and "Session 0 Isolation" (techcommunity.microsoft.com).
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys

logger = logging.getLogger(__name__)

GRAPHICAL_SESSION_TYPES = ("x11", "wayland")


def _loginctl(*args: str) -> str:
    return subprocess.check_output(["loginctl", *args], text=True, timeout=5)


def _parse_loginctl_props(output: str) -> dict:
    props = {}
    for line in output.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            props[key.strip()] = value.strip()
    return props


def active_graphical_session() -> dict | None:
    """Linux: the active graphical session of seat0 as logind properties, or
    None when nobody is logged in graphically (no start attempt then)."""
    try:
        seat = _parse_loginctl_props(_loginctl("show-seat", "seat0", "-p", "ActiveSession"))
        sid = seat.get("ActiveSession", "")
        if not sid:
            return None
        props = _parse_loginctl_props(_loginctl("show-session", sid, "-p", "Type", "-p", "Display", "-p", "RuntimePath"))
        if props.get("Type") not in GRAPHICAL_SESSION_TYPES:
            return None
        props["Id"] = sid
        return props
    except Exception as exc:
        logger.warning("loginctl session detection failed: %s", exc)
        return None


def active_graphical_session_env() -> dict | None:
    """Linux: environment for a GUI child in the active graphical session."""
    session = active_graphical_session()
    if session is None:
        return None
    runtime = session.get("RuntimePath", "")
    env = dict(os.environ)
    if runtime:
        env["XDG_RUNTIME_DIR"] = runtime
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
    display = session.get("Display", "")
    if display:
        env["DISPLAY"] = display
    if session.get("Type") == "wayland":
        env["WAYLAND_DISPLAY"] = env.get("WAYLAND_DISPLAY", "wayland-0")
    return env


def active_session_id() -> int | None:
    """Windows: WTSGetActiveConsoleSessionId; None (0xFFFFFFFF) when no user
    is logged on interactively."""
    if sys.platform != "win32":
        return None
    import ctypes

    try:
        session = ctypes.windll.wtsapi32.WTSGetActiveConsoleSessionId()
    except (AttributeError, OSError):
        return None
    if session == 0xFFFFFFFF:
        return None
    return int(session)


def start_in_active_session_windows(args: list[str]) -> bool:
    """Windows: CreateProcessAsUserW with the token of the active console
    session (WTSQueryUserToken + TokenSessionId), so the GUI shows in the
    interactive session instead of isolated session 0."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    sid = active_session_id()
    if sid is None:
        return False
    wtsapi32 = ctypes.windll.wtsapi32
    advapi32 = ctypes.windll.advapi32
    kernel32 = ctypes.windll.kernel32

    token = wintypes.HANDLE()
    if not wtsapi32.WTSQueryUserToken(sid, ctypes.byref(token)):
        return False
    try:
        primary = wintypes.HANDLE()
        TOKEN_ALL_ACCESS = 0xF01FF
        SecurityImpersonation = 2
        TokenPrimary = 1
        if not advapi32.DuplicateTokenEx(token, TOKEN_ALL_ACCESS, None, SecurityImpersonation, TokenPrimary, ctypes.byref(primary)):
            return False
        try:
            TokenSessionId = 12
            sid_buf = (ctypes.c_uint32 * 1)(sid)
            if not advapi32.SetTokenInformation(primary, TokenSessionId, ctypes.byref(sid_buf), ctypes.sizeof(sid_buf)):
                return False
            si = ctypes.wintypes.STARTUPINFOW()
            si.cb = ctypes.sizeof(si)
            si.lpDesktop = "winsta0\\default"
            pi = ctypes.wintypes.PROCESS_INFORMATION()
            cmdline = " ".join(f'"{a}"' for a in args)
            ok = advapi32.CreateProcessAsUserW(primary, None, cmdline, None, None, False, 0, None, None, ctypes.byref(si), ctypes.byref(pi))
            if not ok:
                return False
            kernel32.CloseHandle(pi.hProcess)
            kernel32.CloseHandle(pi.hThread)
            return True
        finally:
            kernel32.CloseHandle(primary)
    finally:
        kernel32.CloseHandle(token)


def start_gui_in_active_session(args: list[str]) -> str | None:
    """Start a GUI process in the active graphical session.
    Returns None on success, or an error code ("no_active_session") when no
    interactive graphical session exists (no start attempt is made then)."""
    if sys.platform == "win32":
        if active_session_id() is None:
            return "no_active_session"
        return None if start_in_active_session_windows(args) else "start_failed"
    env = active_graphical_session_env()
    if env is None:
        return "no_active_session"
    try:
        subprocess.Popen(args, close_fds=True, env=env)
        return None
    except OSError as exc:
        logger.error("failed to start %s in the active session: %s", args, exc)
        return "start_failed"
