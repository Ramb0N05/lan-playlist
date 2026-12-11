"""Linux playback control (ANF-103, ANF-104): MPRIS via pydbus/dbus-python/CLI, volume via pactl sink-input (ANF-104).

MPRIS volume is broken in the Spotify Linux client and must NOT be used;
the OS mixer axis is pactl. There is no reliable documented mechanism for a
client-internal Spotify volume distinct from the stream volume on Linux, so
MOD-020 reports "unsupported_platform" here (see listener).
"""

from __future__ import annotations

import logging
import re
import subprocess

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
    import dbus  # noqa: F401  (system package python3-dbus)

    _HAS_DBUS = True
except ImportError:
    _HAS_DBUS = False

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


def _mpris_call(method: str, *args) -> object:
    if _HAS_PYDBUS:
        from pydbus import SessionBus

        bus = SessionBus()
        proxy = bus.get(MPRIS_NAME)
        return getattr(proxy, method)(*args)
    if _HAS_DBUS:
        return _mpris_call_dbuspython(method, *args)
    raise RuntimeError(
        f"no D-Bus binding available (pydbus import error: {_PYDBUS_IMPORT_ERROR}; "
        "install daemon[linux] with system python3-gi, or system python3-dbus)"
    )


_warned_missing = set()


def _safe(fn, fallback):
    try:
        return fn()
    except Exception as exc:
        if isinstance(exc, (ImportError, RuntimeError)) and ("pydbus" in str(exc) or "D-Bus" in str(exc)):
            if "pydbus" not in _warned_missing:
                _warned_missing.add("pydbus")
                logger.info("MPRIS control disabled, no D-Bus binding (install daemon[linux] incl. system python3-gi, or python3-dbus)")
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
