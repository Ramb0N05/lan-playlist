"""Active graphical session detection and session-scoped process start (MOD-050).

A daemon started as a system service has no session environment, so a plain
subprocess.Popen starts the Spotify client without a visible window.

Linux: systemd-logind tracks the active session of seat0; `loginctl
show-session` reports Type/Display/RuntimePath/UID/Leader for it. The child
gets DISPLAY (X11), WAYLAND_DISPLAY (Wayland), XAUTHORITY, XDG_RUNTIME_DIR
and DBUS_SESSION_BUS_ADDRESS so it opens in the active graphical session,
and it is started as the logged-in session user (not the daemon's system
service user).

MOD-110 sources:
- org.freedesktop.login1(5): Session properties Type ("x11"/"wayland"),
  Display, RuntimePath (= $XDG_RUNTIME_DIR), UID and Leader (PID of the
  session leader process).
  https://www.freedesktop.org/software/systemd/man/latest/org.freedesktop.login1.html
- The session leader's real environment (WAYLAND_DISPLAY, XAUTHORITY, DISPLAY)
  is read from /proc/<Leader>/environ (proc(5)) instead of guessing
  "wayland-0". https://man7.org/linux/man-pages/man5/proc.5.html
- Wayland socket: $XDG_RUNTIME_DIR/$WAYLAND_DISPLAY, conventional name
  wayland-0; WAYLAND_DISPLAY may also be an absolute path (wayland-book,
  libwayland wl_display_connect). https://wayland-book.com/wayland-display/creation.html
- The Spotify Linux client is a CEF/Chromium app that runs through XWayland
  under a Wayland session by default, so DISPLAY + a valid XAUTHORITY are
  required even on Wayland.
  https://community.spotify.com/t5/Desktop-Linux/Wayland-support/td-p/5231525

MOD-230 sources (where display managers keep the Xauthority cookie file):
- GDM: XAUTHORITY=$XDG_RUNTIME_DIR/gdm/Xauthority for X11 sessions; under
  Wayland mutter starts Xwayland with -auth $XDG_RUNTIME_DIR/.mutter-Xwaylandauth.XXXXXX
  and exports that path as XAUTHORITY in the session environment.
  https://wiki.archlinux.org/title/GDM
  https://wiki.archlinux.org/title/X11vnc#GDM
- SDDM: X11 sessions write the cookie into a random temp file /tmp/xauth_XXXXXX
  (sddm(1)) or /run/sddm/<uuid> (ArchWiki SDDM); the session environment of the
  compositor/XWayland carries the matching XAUTHORITY.
  https://man.archlinux.org/man/sddm.1.en
  https://wiki.archlinux.org/title/SDDM
- LightDM: default user authority file is ~/.Xauthority (UserAuthFile).
  https://wiki.archlinux.org/title/LightDM
- Plain X11/startx and the X default: ~/.Xauthority.
  https://wiki.archlinux.org/title/Privilege_elevation_for_graphical_applications
- XWayland under Wayland only authorizes clients that present the cookie of
  the file the compositor passed via -auth; without a valid XAUTHORITY an X11
  client dies with "Authorization required, but no authorization protocol
  specified". https://wiki.archlinux.org/title/Wayland
Therefore XAUTHORITY is resolved by the documented chain in resolve_xauthority():
1) the session leader's environment, 2) the environment of the session's
XWayland/compositor process (PID via psutil, /proc/<pid>/environ),
3) the documented convention paths, only when the file exists and is readable.
DISPLAY and WAYLAND_DISPLAY always come from the real session, never guessed.

Windows: services run in Session 0 (Session 0 isolation) and cannot show UI
in the interactive session. The documented way is
WTSGetActiveConsoleSessionId -> WTSQueryUserToken -> SetTokenInformation
(TokenSessionId) -> CreateProcessAsUserW. Sources: Microsoft Learn
"Interactive Services" and "Session 0 Isolation" (techcommunity.microsoft.com).
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading

logger = logging.getLogger(__name__)

GRAPHICAL_SESSION_TYPES = ("x11", "wayland")

# MOD-220: child process output goes to this logger, so the LogRingBuffer on the
# root logger captures it and transports it to the backend (daemon log tab)
CHILD_LOGGER_NAME = "daemon.child"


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
        props = _parse_loginctl_props(
            _loginctl("show-session", sid, "-p", "Type", "-p", "Display", "-p", "RuntimePath", "-p", "UID", "-p", "Leader")
        )
        if props.get("Type") not in GRAPHICAL_SESSION_TYPES:
            return None
        props["Id"] = sid
        return props
    except Exception as exc:
        logger.warning("loginctl session detection failed: %s", exc)
        return None


def _read_proc_environ(pid: int) -> dict:
    """MOD-110: real environment of the session leader process via
    /proc/<pid>/environ (proc(5), NUL-separated); {} when unreadable."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        key, sep, value = entry.partition(b"=")
        if sep and key:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _session_user_home(uid: int | None) -> str | None:
    if uid is None:
        return None
    try:
        import pwd

        return pwd.getpwuid(uid).pw_dir
    except Exception:
        return None


# MOD-230: XWayland and the common Wayland compositors that own the X cookie
_XWAYLAND_COMPOSITOR_NAMES = {
    "xwayland", "mutter", "gnome-shell", "kwin_wayland", "plasmashell",
    "sway", "hyprland", "weston", "cage", "river", "wayfire",
}


def _xwayland_compositor_env_xauthority(uid: int | None) -> str | None:
    """MOD-230, stage 2: XAUTHORITY from the environment of the session's
    XWayland/compositor process (PID found via psutil, environment read from
    /proc/<pid>/environ). The compositor starts XWayland with -auth <file> and
    exports that file as XAUTHORITY, so this is the authoritative source under
    Wayland (GDM/mutter, SDDM, KDE, ...)."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        for proc in psutil.process_iter(["name", "pid"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if name not in _XWAYLAND_COMPOSITOR_NAMES:
                    continue
                if uid is not None:
                    try:
                        if proc.uids().real != uid:
                            continue
                    except Exception:
                        pass  # uid unknown -> do not filter by owner
                env = _read_proc_environ(proc.info["pid"])
                xa = env.get("XAUTHORITY")
                if xa:
                    return xa
            except Exception:
                continue
    except Exception:
        return None
    return None


def _xauthority_candidates(session: dict, uid: int | None) -> list[str]:
    """MOD-230, stage 3: documented display-manager convention paths for the
    cookie file (GDM X11: $XDG_RUNTIME_DIR/Xauthority and
    $XDG_RUNTIME_DIR/gdm/Xauthority; mutter under Wayland:
    $XDG_RUNTIME_DIR/.mutter-Xwaylandauth.*; LightDM/startx/X11 default:
    ~/.Xauthority). SDDM's random /tmp/xauth_XXXXXX or /run/sddm/<uuid> files
    are only reachable via the session environment (stage 1/2), not by path."""
    import glob

    runtime = session.get("RuntimePath", "")
    home = _session_user_home(uid)
    candidates: list[str] = []
    if runtime:
        candidates.append(os.path.join(runtime, "Xauthority"))  # GDM X11 convention
        candidates.append(os.path.join(runtime, "gdm", "Xauthority"))  # GDM per-user dir
        try:
            candidates.extend(sorted(glob.glob(os.path.join(runtime, ".mutter-Xwaylandauth.*"))))
        except Exception:
            pass
    if home:
        candidates.append(os.path.join(home, ".Xauthority"))  # LightDM / startx / X11 default
    return candidates


def resolve_xauthority(session: dict, leader_env: dict, uid: int | None) -> tuple[str | None, str]:
    """MOD-230: documented detection chain for the Xauthority cookie file.
    Returns (path, stage) with stage one of "leader-env",
    "xwayland-compositor-env", "convention-path:<path>" or "none"."""
    xa = leader_env.get("XAUTHORITY")
    if xa:
        return xa, "leader-env"  # stage 1: the real session environment is authoritative
    xa = _xwayland_compositor_env_xauthority(uid)
    if xa:
        return xa, "xwayland-compositor-env"  # stage 2: compositor/XWayland set it
    for candidate in _xauthority_candidates(session, uid):
        if os.path.exists(candidate) and os.access(candidate, os.R_OK):
            return candidate, f"convention-path:{candidate}"  # stage 3: only existing, readable files
    return None, "none"


def _wayland_display(session: dict, leader_env: dict) -> str | None:
    """MOD-110: WAYLAND_DISPLAY from the real session (leader environment or an
    existing wayland-* socket in $XDG_RUNTIME_DIR) - never guessed."""
    wd = leader_env.get("WAYLAND_DISPLAY")
    if wd:
        return wd
    runtime = session.get("RuntimePath", "")
    if runtime:
        try:
            sockets = sorted(n for n in os.listdir(runtime) if n.startswith("wayland-"))
        except OSError:
            sockets = []
        if sockets:
            return sockets[0]
    return None


def _session_uid(session: dict) -> int | None:
    try:
        return int(session.get("UID", "")) if session.get("UID") else None
    except (TypeError, ValueError):
        return None


def active_session_uid() -> int | None:
    """MOD-110: UID of the logged-in user of the active graphical session."""
    session = active_graphical_session()
    return _session_uid(session) if session else None


def active_graphical_session_env() -> dict | None:
    """Linux: environment for a GUI child in the active graphical session,
    including XAUTHORITY and the session's real WAYLAND_DISPLAY (MOD-110)."""
    session = active_graphical_session()
    if session is None:
        return None
    runtime = session.get("RuntimePath", "")
    env = dict(os.environ)
    if runtime:
        env["XDG_RUNTIME_DIR"] = runtime
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
    leader_env: dict = {}
    if session.get("Leader"):
        try:
            leader_env = _read_proc_environ(int(session["Leader"]))
        except (TypeError, ValueError):
            leader_env = {}
    display = session.get("Display", "") or leader_env.get("DISPLAY", "")
    if display:
        env["DISPLAY"] = display
    uid = _session_uid(session)
    xauthority, xa_stage = resolve_xauthority(session, leader_env, uid)
    if xauthority:
        env["XAUTHORITY"] = xauthority
    else:
        logger.error(
            "MOD-230: no XAUTHORITY resolved for the active graphical session "
            "(chain: leader-env -> xwayland/compositor env -> convention paths %s); "
            "an X11 client (Spotify via XWayland) would die with 'Authorization required'",
            _xauthority_candidates(session, uid),
        )
    if session.get("Type") == "wayland":
        wayland_display = _wayland_display(session, leader_env)
        if wayland_display:
            env["WAYLAND_DISPLAY"] = wayland_display
    home = _session_user_home(uid)
    if home:
        env["HOME"] = home
    return env


def _log_launch_env(args: list[str], env: dict, uid: int | None) -> None:
    """MOD-230: log the assembled child environment before every start - key
    names in full, values only for display/runtime keys, never tokens/secrets."""
    safe_value_keys = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "HOME")
    shown = {k: env[k] for k in safe_value_keys if k in env}
    logger.info(
        "starting %s in the active graphical session as uid=%s: env keys=%s values=%s",
        args, uid, sorted(env.keys()), shown,
    )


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


def _pump_child_stream(stream, proc_name: str, level: int, log: logging.Logger) -> None:
    """MOD-220: read one child output stream line by line and re-log every line
    (stdout -> INFO, stderr -> WARNING) with the process name, so child output
    lands in the daemon log ring buffer. Runs in a daemon thread: the pipes never
    block the child and the daemon never waits for the process to end."""
    try:
        for line in iter(stream.readline, ""):
            line = line.rstrip("\r\n")
            if line:
                log.log(level, "%s: %s", proc_name, line)
    except Exception as exc:
        log.warning("%s: output stream ended with %s", proc_name, exc)
    finally:
        try:
            stream.close()
        except Exception:
            pass


def spawn_output_pumps(proc, proc_name: str) -> list[threading.Thread]:
    """MOD-220: attach line-reading daemon threads to the child's stdout/stderr pipes."""
    child_logger = logging.getLogger(CHILD_LOGGER_NAME)
    threads: list[threading.Thread] = []
    for stream, level in ((getattr(proc, "stdout", None), logging.INFO), (getattr(proc, "stderr", None), logging.WARNING)):
        if stream is None:
            continue
        t = threading.Thread(target=_pump_child_stream, args=(stream, proc_name, level, child_logger), daemon=True)
        t.start()
        threads.append(t)
    return threads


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
    uid = active_session_uid()
    if "XAUTHORITY" not in env:
        # MOD-230: no cookie file resolved anywhere in the chain -> a defined
        # error with diagnosis (logged above) instead of a start that dies with
        # "Authorization required, but no authorization protocol specified"
        logger.error("not starting %s: no XAUTHORITY resolved for the active session (see diagnosis above)", args)
        return "no_xauthority"
    _log_launch_env(args, env, uid)
    try:
        kwargs: dict = {"close_fds": True, "env": env, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
        if uid is not None:
            # MOD-110: run the client as the logged-in session user, not as the
            # system-service user of the daemon (Popen user= does setuid/setgid)
            kwargs["user"] = uid
        proc = subprocess.Popen(args, **kwargs)
        # MOD-220: pipe the child's stdout/stderr into the daemon log (ring buffer)
        spawn_output_pumps(proc, os.path.basename(args[0]) if args else "child")
        return None
    except OSError as exc:
        logger.error("failed to start %s in the active session: %s", args, exc)
        return "start_failed"
