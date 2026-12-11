"""Linux playback control (ANF-103, ANF-104): MPRIS via pydbus -> dbus-python -> CLI fallback, volume via pactl sink-input (ANF-104).

MPRIS volume is broken in the Spotify Linux client and must NOT be used;
the OS mixer axis is pactl. There is no reliable documented mechanism for a
client-internal Spotify volume distinct from the stream volume on Linux, so
MOD-020 reports "unsupported_platform" here (see listener).

MOD-030: the D-Bus variant is detected per stage - pydbus, dbus-python
(module dbus), then the CLI tools busctl/gdbus/dbus-send (shutil.which) -
so control works even when no Python binding is importable (e.g. a venv
without system site-packages hides the system python-dbus/python3-gi).
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys

logger = logging.getLogger(__name__)

MPRIS_NAME = "org.mpris.MediaPlayer2.spotify"

# MOD-020: MPRIS Volume is broken in the Spotify Linux client (documented in
# the Spotify community and ArchWiki MPRIS page), and no other reliable
# mechanism for the client-internal volume exists on Linux -> unsupported
SPOTIFY_VOLUME_SUPPORTED = False


try:
    import pydbus  # noqa: F401

    _HAS_PYDBUS = True
    _PYDBUS_IMPORT_ERROR: Exception | None = None
except ImportError as exc:
    # pydbus needs system PyGObject (python3-gi); log the real cause for diagnosis
    _HAS_PYDBUS = False
    _PYDBUS_IMPORT_ERROR = exc
    logger.info("pydbus import failed (%s) - trying dbus-python fallback", exc)

try:
    import dbus  # noqa: F401  (system package python-dbus on Arch/CachyOS, python3-dbus on Debian)

    _HAS_DBUS = True
    _DBUS_IMPORT_ERROR: Exception | None = None
except ImportError as exc:
    _HAS_DBUS = False
    _DBUS_IMPORT_ERROR = exc

CLI_TOOLS = ("busctl", "gdbus", "dbus-send")


def detect_dbus_backend() -> str | None:
    """MOD-030: active D-Bus variant - "pydbus", "dbus-python", "cli" or None."""
    if _HAS_PYDBUS:
        return "pydbus"
    if _HAS_DBUS:
        return "dbus-python"
    for tool in CLI_TOOLS:
        if shutil.which(tool):
            return "cli"
    return None


def _venv_cause() -> str:
    """Diagnosed cause when system bindings are invisible: a venv without
    system site-packages (install.sh creates one via plain `python3 -m venv`)."""
    if sys.prefix != sys.base_prefix:
        return (
            f"diagnosed cause: running inside a virtualenv without system site-packages "
            f"(sys.prefix={sys.prefix}); system packages are not visible there - recreate the "
            f"venv with --system-site-packages or pip-install the bindings into the venv"
        )
    return "diagnosed cause: bindings not importable in the current interpreter (not a venv); check the system packages"


def _no_binding_message() -> str:
    return (
        "no D-Bus binding available "
        f"(pydbus import error: {_PYDBUS_IMPORT_ERROR}; dbus import error: {_DBUS_IMPORT_ERROR}). "
        "Install system packages python-dbus (Arch/CachyOS) or python3-dbus (Debian) plus "
        "python-gobject (Arch/CachyOS) or python3-gi (Debian); "
        f"{_venv_cause()}. Control falls back to CLI tools (busctl/gdbus/dbus-send) when present."
    )

MPRIS_IFACE = "org.mpris.MediaPlayer2.Player"
MPRIS_PATH = "/org/mpris/MediaPlayer2"

# PLA-013: MPRIS Position is read via a three-stage CLI fallback chain
# (busctl -> gdbus -> dbus-send) against the user's session bus. Output
# formats verified against the real Spotify client (microseconds):
#   busctl:    "x 53940000"
#   gdbus:     "(<int64 53940000>,)"
#   dbus-send: "variant       int64 53940000"  (whitespace varies -> regex)
_POSITION_STAGES = (
    (
        "busctl",
        ("busctl", "--user", "get-property", MPRIS_NAME, MPRIS_PATH, MPRIS_IFACE, "Position"),
        re.compile(r"^\s*x\s+(\d+)\s*$", re.MULTILINE),
    ),
    (
        "gdbus",
        (
            "gdbus", "call", "--session", "--dest", MPRIS_NAME,
            "--object-path", MPRIS_PATH,
            "--method", "org.freedesktop.DBus.Properties.Get", MPRIS_IFACE, "Position",
        ),
        re.compile(r"<int64\s+(\d+)\s*>"),
    ),
    (
        "dbus-send",
        (
            "dbus-send", "--session", "--print-reply", f"--dest={MPRIS_NAME}", MPRIS_PATH,
            "org.freedesktop.DBus.Properties.Get", f"string:{MPRIS_IFACE}", "string:Position",
        ),
        re.compile(r"variant\s+int64\s+(\d+)"),
    ),
)

_position_stage_logged: set[str] = set()


def _log_stage_skip(stage: str, reason: str) -> None:
    if stage not in _position_stage_logged:
        _position_stage_logged.add(stage)
        logger.info("MPRIS Position stage %s skipped (%s), trying next stage", stage, reason)


def read_position_ms() -> int | None:
    """Read org.mpris.MediaPlayer2.Player.Position (microseconds) via the CLI
    fallback chain and convert to whole milliseconds. Returns None when all
    stages fail; never raises."""
    for stage, cmd, pattern in _POSITION_STAGES:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        except FileNotFoundError:
            _log_stage_skip(stage, "tool not installed")
            continue
        except Exception as exc:
            _log_stage_skip(stage, f"{type(exc).__name__}: {exc}")
            continue
        if proc.returncode != 0:
            _log_stage_skip(stage, f"exit code {proc.returncode}")
            continue
        match = pattern.search(proc.stdout or "")
        if not match:
            _log_stage_skip(stage, "unparseable output")
            continue
        return int(match.group(1)) // 1000
    return None


def _mpris_call_dbuspython(method: str, *args) -> object:
    bus = dbus.SessionBus()
    obj = bus.get_object(MPRIS_NAME, MPRIS_PATH)
    short = method.split(".")[-1]
    if method.startswith("org.mpris.MediaPlayer2.Player.") and short not in ("Play", "Pause", "PlayPause", "Next", "Previous", "Stop"):
        props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
        return props.Get(MPRIS_IFACE, short)
    iface = dbus.Interface(obj, MPRIS_IFACE)
    return getattr(iface, short)(*args)


# MOD-030: CLI control fallback chain (used when no Python binding imports)
_CONTROL_METHODS = ("Play", "Pause", "PlayPause", "Next", "Previous", "Stop")


def _cli_control_stages(short: str):
    return (
        ("busctl", ("busctl", "--user", "call", MPRIS_NAME, MPRIS_PATH, MPRIS_IFACE, short)),
        ("gdbus", ("gdbus", "call", "--session", "--dest", MPRIS_NAME, "--object-path", MPRIS_PATH, "--method", f"{MPRIS_IFACE}.{short}")),
        ("dbus-send", ("dbus-send", "--session", "--print-reply", f"--dest={MPRIS_NAME}", MPRIS_PATH, f"{MPRIS_IFACE}.{short}")),
    )


def _cli_get_stages(prop: str):
    return (
        ("busctl", ("busctl", "--user", "get-property", MPRIS_NAME, MPRIS_PATH, MPRIS_IFACE, prop)),
        ("gdbus", ("gdbus", "call", "--session", "--dest", MPRIS_NAME, "--object-path", MPRIS_PATH, "--method", "org.freedesktop.DBus.Properties.Get", MPRIS_IFACE, prop)),
        ("dbus-send", ("dbus-send", "--session", "--print-reply", f"--dest={MPRIS_NAME}", MPRIS_PATH, "org.freedesktop.DBus.Properties.Get", f"string:{MPRIS_IFACE}", f"string:{prop}")),
    )


def _parse_cli_property(stdout: str, tool: str):
    """Best-effort parse of a scalar property from CLI output; None when unparseable."""
    if tool == "busctl":
        m = re.search(r'^\s*s\s+"(.*)"\s*$', stdout or "", re.MULTILINE)
        if m:
            return m.group(1)
        m = re.search(r"^\s*x\s+(\d+)\s*$", stdout or "", re.MULTILINE)
        if m:
            return int(m.group(1))
        return None
    if tool == "gdbus":
        m = re.search(r"\('(.*)',\)", stdout or "")
        if m:
            return m.group(1)
        m = re.search(r"<int64\s+(\d+)\s*>", stdout or "")
        if m:
            return int(m.group(1))
        return None
    m = re.search(r'string\s+"(.*)"', stdout or "")
    if m:
        return m.group(1)
    m = re.search(r"variant\s+int64\s+(\d+)", stdout or "")
    if m:
        return int(m.group(1))
    return None


def _mpris_call_cli(method: str, *args):
    """MOD-030: last fallback - drive MPRIS via busctl -> gdbus -> dbus-send."""
    short = method.split(".")[-1]
    if short in _CONTROL_METHODS:
        stages = _cli_control_stages(short)
        for tool, cmd in stages:
            if not shutil.which(tool):
                _log_stage_skip(tool, "tool not installed")
                continue
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            except Exception as exc:
                _log_stage_skip(tool, f"{type(exc).__name__}: {exc}")
                continue
            if proc.returncode == 0:
                return True
            _log_stage_skip(tool, f"exit code {proc.returncode}")
        raise RuntimeError(_no_binding_message())
    stages = _cli_get_stages(short)
    for tool, cmd in stages:
        if not shutil.which(tool):
            _log_stage_skip(tool, "tool not installed")
            continue
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        except Exception as exc:
            _log_stage_skip(tool, f"{type(exc).__name__}: {exc}")
            continue
        if proc.returncode == 0:
            value = _parse_cli_property(proc.stdout, tool)
            if value is not None:
                return value
            _log_stage_skip(tool, "unparseable output")
            continue
        _log_stage_skip(tool, f"exit code {proc.returncode}")
    raise RuntimeError(_no_binding_message())


def _mpris_call(method: str, *args) -> object:
    if _HAS_PYDBUS:
        from pydbus import SessionBus

        bus = SessionBus()
        proxy = bus.get(MPRIS_NAME)
        return getattr(proxy, method)(*args)
    if _HAS_DBUS:
        return _mpris_call_dbuspython(method, *args)
    return _mpris_call_cli(method, *args)


_warned_missing = set()


def _safe(fn, fallback):
    try:
        return fn()
    except Exception as exc:
        if isinstance(exc, (ImportError, RuntimeError)) and ("pydbus" in str(exc) or "D-Bus" in str(exc) or "dbus" in str(exc)):
            if "pydbus" not in _warned_missing:
                _warned_missing.add("pydbus")
                logger.info("MPRIS control via libraries disabled: %s", _no_binding_message())
        else:
            logger.warning("%s failed: %s", getattr(fn, "__name__", "call"), exc)
        return fallback


def play() -> bool:
    return _safe(lambda: _mpris_call("Play") or True, False)


def pause() -> bool:
    return _safe(lambda: _mpris_call("Pause") or True, False)


def toggle() -> bool:
    return _safe(lambda: _mpris_call("PlayPause") or True, False)


def set_volume(percent: int) -> bool:
    """Set the PulseAudio/PipeWire sink-input level of the Spotify process (ANF-104)."""

    def _do() -> bool:
        out = subprocess.check_output(["pactl", "list", "sink-inputs", "short"], text=True)
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 5 and "spotify" in parts[4].lower():
                subprocess.check_call(["pactl", "set-sink-input-volume", parts[0], f"{max(0, min(100, percent))}%"])
                return True
        logger.warning("no spotify sink-input found")
        return False

    return _safe(_do, False)


def set_spotify_volume(percent: int) -> bool:
    """MOD-020: client-internal Spotify volume. Not supported on Linux - MPRIS
    Volume is broken in the Spotify client; the audible client level is the
    pactl sink-input (covered by set_volume)."""
    logger.info("spotify_volume unsupported on Linux (MPRIS Volume broken in the Spotify client)")
    return False


def get_state() -> dict:
    def _do() -> dict:
        status = _mpris_call("org.mpris.MediaPlayer2.Player.PlaybackStatus")
        metadata = _mpris_call("org.mpris.MediaPlayer2.Player.Metadata")
        return {
            "playing": status == "Playing",
            "title": str(metadata.get("xesam:title", "")),
            "artist": str(metadata.get("xesam:artist", [""])[0]) if metadata.get("xesam:artist") else "",
            "position_ms": read_position_ms(),
        }

    return _safe(_do, {"playing": False, "title": None, "artist": None, "position_ms": None, "error": "unavailable"})
