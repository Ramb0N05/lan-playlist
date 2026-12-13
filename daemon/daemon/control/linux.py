"""Linux playback control (ANF-103, ANF-104): MPRIS via pydbus -> dbus-python -> CLI fallback, volume via pactl sink-input (ANF-104), default-device volume via pactl set-sink-volume (MOD-310).

MPRIS volume is broken in the Spotify Linux client and must NOT be used;
the Spotify stream axis is the pactl sink-input (set_volume), the default
output device axis is the pactl sink (set_device_volume).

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
    if method.startswith("org.mpris.MediaPlayer2.Player.") and short not in ("Play", "Pause", "PlayPause", "Next", "Previous", "Stop", "OpenUri"):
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


# MOD-100: the a{sv} Metadata property is not a scalar - each CLI tool prints it
# differently, so there is one parser per tool (fixtures built from real output):
#   busctl get-property:  line-per-entry  "xesam:title"  s "Song";   "xesam:artist"  as 2 "A" "B";
#   gdbus call:           Python-dict literal  {'xesam:title': <'Song'>, 'mpris:length': <int64 123>, ...}
#   dbus-send:            nested variant lines  dict entry ( string "xesam:title" / variant variant string "Song" )
METADATA_FIELDS = ("xesam:title", "xesam:artist", "xesam:album", "mpris:length", "mpris:trackid")

_QUOTED = r'"((?:[^"\\]|\\.)*)"'
_QUOTED_SQ = r"'((?:[^'\\]|\\.)*)'"


def _busctl_metadata(stdout: str) -> dict:
    meta: dict = {}
    for line in stdout.splitlines():
        m = re.search(r'"([^"]+)"\s+([a-z]+)\s+(.*?);?\s*}?\s*$', line)
        if not m:
            continue
        key, sig, rest = m.groups()
        if sig in ("s", "o"):
            v = re.search(_QUOTED, rest)
            meta[key] = v.group(1) if v else None
        elif sig == "x":
            v = re.search(r"(\d+)", rest)
            meta[key] = int(v.group(1)) if v else None
        elif sig == "as":
            meta[key] = re.findall(_QUOTED, rest)
    return meta


def _gdbus_metadata(stdout: str) -> dict:
    meta: dict = {}
    # gdbus prints a Python-dict literal; values are GVariant text inside <...>
    for m in re.finditer(r"'([^']+)':\s*<([^<>]*)>", stdout):
        key, raw = m.group(1), m.group(2).strip()
        if raw.startswith("'") or raw.startswith("objectpath "):
            q = re.search(_QUOTED_SQ, raw)
            meta[key] = q.group(1) if q else raw.strip("'")
        elif raw.startswith("int64 "):
            meta[key] = int(raw.split(None, 1)[1])
        elif raw.startswith("["):
            meta[key] = re.findall(_QUOTED_SQ, raw)
        else:
            meta[key] = raw
    return meta


def _dbus_send_metadata(stdout: str) -> dict:
    meta: dict = {}
    lines = stdout.splitlines()
    pending_key: str | None = None
    array_key: str | None = None
    for line in lines:
        if array_key is not None:
            if "]" in line:
                array_key = None
            else:
                v = re.search(r'string\s+' + _QUOTED, line)
                if v:
                    meta[array_key].append(v.group(1))
            continue
        key_m = re.search(r'variant\s+string\s+"([^"]+)"\s*$', line)
        if key_m and pending_key is None:
            pending_key = key_m.group(1)
            continue
        if pending_key is None:
            continue
        val_m = re.search(r"variant(?:\s+variant)?\s+(\w+)\s+(.*)$", line)
        if not val_m:
            continue
        typ, rest = val_m.groups()
        if typ == "array":
            meta[pending_key] = []
            array_key = pending_key
            pending_key = None
        elif typ == "int64":
            meta[pending_key] = int(rest.strip())
            pending_key = None
        else:  # string, objectpath, ...
            q = re.search(_QUOTED, rest)
            meta[pending_key] = q.group(1) if q else rest.strip()
            pending_key = None
    return meta


def _parse_cli_metadata(stdout: str, tool: str) -> dict | None:
    """MOD-100: parse the a{sv} Metadata dict from CLI output. Returns a dict
    with the METADATA_FIELDS keys (None per field when unparseable), or None
    when the output is not a metadata dict at all."""
    parsers = {"busctl": _busctl_metadata, "gdbus": _gdbus_metadata, "dbus-send": _dbus_send_metadata}
    parser = parsers.get(tool)
    if parser is None:
        return None
    try:
        raw = parser(stdout or "")
    except Exception:
        return None
    if not isinstance(raw, dict) or not any(k in raw for k in METADATA_FIELDS):
        return None
    meta: dict = {}
    for field in METADATA_FIELDS:
        val = raw.get(field)
        if field == "xesam:artist":
            if isinstance(val, list):
                meta[field] = [str(v) for v in val]
            elif isinstance(val, str) and val:
                meta[field] = [val]
            else:
                meta[field] = None
        elif field == "mpris:length":
            meta[field] = int(val) if isinstance(val, int) or (isinstance(val, str) and val.isdigit()) else None
        else:
            meta[field] = str(val) if val not in (None, "") else None
    return meta


def _parse_cli_property(stdout: str, tool: str):
    """Best-effort parse of a scalar property from CLI output; None when unparseable.
    Handles strings, int64 and boolean (b true / <true> / variant boolean true) -
    the boolean form is needed for the MPRIS Shuffle property (D-102)."""
    if tool == "busctl":
        m = re.search(r'^\s*s\s+"(.*)"\s*$', stdout or "", re.MULTILINE)
        if m:
            return m.group(1)
        m = re.search(r"^\s*b\s+(true|false)\s*$", stdout or "", re.MULTILINE)
        if m:
            return m.group(1) == "true"
        m = re.search(r"^\s*x\s+(\d+)\s*$", stdout or "", re.MULTILINE)
        if m:
            return int(m.group(1))
        return None
    if tool == "gdbus":
        m = re.search(r"\('(.*)',\)", stdout or "")
        if m:
            return m.group(1)
        m = re.search(r"<(true|false)>", stdout or "")
        if m:
            return m.group(1) == "true"
        m = re.search(r"<int64\s+(\d+)\s*>", stdout or "")
        if m:
            return int(m.group(1))
        return None
    m = re.search(r'string\s+"(.*)"', stdout or "")
    if m:
        return m.group(1)
    m = re.search(r"variant\s+boolean\s+(true|false)", stdout or "")
    if m:
        return m.group(1) == "true"
    m = re.search(r"variant\s+int64\s+(\d+)", stdout or "")
    if m:
        return int(m.group(1))
    return None


def _cli_open_uri_stages(uri: str):
    """MOD-370: OpenUri(Uri) argument signature per CLI tool (string 's')."""
    return (
        ("busctl", ("busctl", "--user", "call", MPRIS_NAME, MPRIS_PATH, MPRIS_IFACE, "OpenUri", "s", uri)),
        ("gdbus", ("gdbus", "call", "--session", "--dest", MPRIS_NAME, "--object-path", MPRIS_PATH, "--method", f"{MPRIS_IFACE}.OpenUri", uri)),
        ("dbus-send", ("dbus-send", "--session", "--print-reply", f"--dest={MPRIS_NAME}", MPRIS_PATH, f"{MPRIS_IFACE}.OpenUri", f"string:{uri}")),
    )


def _mpris_call_cli(method: str, *args):
    """MOD-030: last fallback - drive MPRIS via busctl -> gdbus -> dbus-send."""
    short = method.split(".")[-1]
    if short == "OpenUri":
        uri = args[0] if args else ""
        for tool, cmd in _cli_open_uri_stages(uri):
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
            if short == "Metadata":
                # MOD-100: a{sv} metadata needs the per-tool dict parser, not the scalar parser
                meta = _parse_cli_metadata(proc.stdout, tool)
                if meta is not None:
                    return meta
                _log_stage_skip(tool, "unparseable output")
                continue
            value = _parse_cli_property(proc.stdout, tool)
            if value is not None:
                return value
            _log_stage_skip(tool, "unparseable output")
            continue
        _log_stage_skip(tool, f"exit code {proc.returncode}")
    raise RuntimeError(_no_binding_message())


def _mpris_call_pydbus(method: str, *args) -> object:
    """MOD-300: pydbus needs the object path as the 2nd argument of bus.get();
    a bare bus.get(name) raises "object does not export any interfaces".
    Fully qualified method strings are split into interface and member and
    invoked on the interface proxy (proxy[iface]); properties resolve as
    attributes of the interface proxy."""
    from pydbus import SessionBus

    bus = SessionBus()
    proxy = bus.get(MPRIS_NAME, MPRIS_PATH)
    if "." in method:
        iface_name, _, member = method.rpartition(".")
    else:
        iface_name, member = MPRIS_IFACE, method
    iface = proxy[iface_name]
    attr = getattr(iface, member)
    # properties resolve to plain values on the interface proxy, methods are callable
    return attr(*args) if callable(attr) else attr


# MOD-371: runtime fallback chain - a module that imports but fails at runtime
# (SessionBus/GLib/proxy errors) must not end the chain; the next stage is tried.
# The last working stage is cached sticky and tried first; if it fails again the
# chain continues in the defined order. Stage failures are logged throttled:
# one WARNING line per stage and reason per daemon start (no per-heartbeat spam).
_mpris_stage_warned: set[tuple[str, str]] = set()
_sticky_mpris_stage: str | None = None


def _log_stage_failure(stage: str, reason: str) -> None:
    key = (stage, reason)
    if key not in _mpris_stage_warned:
        _mpris_stage_warned.add(key)
        logger.warning("MPRIS stage %s failed (%s); trying next stage", stage, reason)


def _mpris_call(method: str, *args) -> object:
    global _sticky_mpris_stage
    stages: list[tuple[str, object]] = []
    if _HAS_PYDBUS:
        stages.append(("pydbus", _mpris_call_pydbus))
    if _HAS_DBUS:
        stages.append(("dbus-python", _mpris_call_dbuspython))
    stages.append(("cli", _mpris_call_cli))
    if _sticky_mpris_stage is not None:
        # stable sort: the sticky stage first, the rest keep the defined order
        stages.sort(key=lambda s: s[0] != _sticky_mpris_stage)
    for stage, fn in stages:
        try:
            result = fn(method, *args)
        except Exception as exc:
            _log_stage_failure(stage, f"{type(exc).__name__}: {exc}")
            continue
        _sticky_mpris_stage = stage
        return result
    raise RuntimeError(_no_binding_message())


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


def next() -> bool:
    """D-103: MPRIS org.mpris.MediaPlayer2.Player.Next via the existing chain
    ("Next" is already in _CONTROL_METHODS, so the CLI fallback drives it too)."""
    return _safe(lambda: _mpris_call("Next") or True, False)


def _mpris_set_property_pydbus(prop: str, value) -> object:
    from pydbus import SessionBus

    bus = SessionBus()
    proxy = bus.get(MPRIS_NAME, MPRIS_PATH)
    iface = proxy[MPRIS_IFACE]
    setattr(iface, prop, value)  # writable MPRIS properties set via Properties.Set
    return True


def _mpris_set_property_dbuspython(prop: str, value) -> object:
    bus = dbus.SessionBus()
    obj = bus.get_object(MPRIS_NAME, MPRIS_PATH)
    props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
    if isinstance(value, bool):
        props.Set(MPRIS_IFACE, prop, dbus.Boolean(value))
    else:
        props.Set(MPRIS_IFACE, prop, dbus.String(str(value)))
    return True


def _cli_set_property_stages(prop: str, sig: str, value_text: str):
    """D-103: org.freedesktop.DBus.Properties.Set(iface, prop, variant) per CLI tool.
    sig/value_text: "b" "true"|"false" for Shuffle, "s" "'Playlist'" for LoopStatus."""
    return (
        ("busctl", ("busctl", "--user", "set-property", MPRIS_NAME, MPRIS_PATH, MPRIS_IFACE, prop, sig, value_text)),
        ("gdbus", ("gdbus", "call", "--session", "--dest", MPRIS_NAME, "--object-path", MPRIS_PATH, "--method", "org.freedesktop.DBus.Properties.Set", MPRIS_IFACE, prop, f"<{value_text}>")),
        ("dbus-send", ("dbus-send", "--session", "--print-reply", f"--dest={MPRIS_NAME}", MPRIS_PATH, "org.freedesktop.DBus.Properties.Set", f"string:{MPRIS_IFACE}", f"string:{prop}", f"variant:{sig}:{value_text}")),
    )


def _mpris_set_property(prop: str, value) -> object:
    """D-103: set a writable MPRIS property (Shuffle bool, LoopStatus string) via
    the same runtime fallback chain as _mpris_call (pydbus -> dbus-python -> CLI);
    the last working stage is sticky like in _mpris_call."""
    global _sticky_mpris_stage
    is_bool = isinstance(value, bool)
    sig = "b" if is_bool else "s"
    value_text = ("true" if value else "false") if is_bool else f"'{value}'"

    def _cli():
        for tool, cmd in _cli_set_property_stages(prop, sig, value_text):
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

    stages: list[tuple[str, object]] = []
    if _HAS_PYDBUS:
        stages.append(("pydbus", lambda: _mpris_set_property_pydbus(prop, value)))
    if _HAS_DBUS:
        stages.append(("dbus-python", lambda: _mpris_set_property_dbuspython(prop, value)))
    stages.append(("cli", _cli))
    if _sticky_mpris_stage is not None:
        stages.sort(key=lambda s: s[0] != _sticky_mpris_stage)
    for stage, fn in stages:
        try:
            result = fn()
        except Exception as exc:
            _log_stage_failure(stage, f"{type(exc).__name__}: {exc}")
            continue
        _sticky_mpris_stage = stage
        return result
    raise RuntimeError(_no_binding_message())


_LOOP_TO_MPRIS = {"off": "None", "track": "Track", "playlist": "Playlist"}  # D-103


def set_shuffle(state: bool) -> bool:
    """D-103: MPRIS Shuffle (read-write per the MPRIS spec) via Properties.Set."""
    return _safe(lambda: bool(_mpris_set_property("Shuffle", bool(state))), False)


def set_loop(mode: str) -> bool:
    """D-103: MPRIS LoopStatus ("None"|"Track"|"Playlist") via Properties.Set;
    app vocabulary "off"|"track"|"playlist" is mapped; unknown mode -> False."""
    mpris = _LOOP_TO_MPRIS.get(str(mode))
    if mpris is None:
        return False
    return _safe(lambda: bool(_mpris_set_property("LoopStatus", mpris)), False)


def open_uri(uri: str) -> bool:
    """MOD-370: MPRIS org.mpris.MediaPlayer2.Player.OpenUri - the only documented
    local-client mechanism to load a URI without the Web API (pydbus -> dbus-python
    -> busctl/gdbus/dbus-send). A track URI with ?context= starts playback inside
    that context; a bare playlist URI only opens the view (client-version dependent).
    Sources: MPRIS spec https://specifications.freedesktop.org/mpris-spec/latest/Player_Interface.html
    ; community reports community.spotify.com threads 1208249 / 1233569."""
    if not uri:
        return False
    return _safe(lambda: bool(_mpris_call("org.mpris.MediaPlayer2.Player.OpenUri", uri)), False)


def _session_env() -> dict | None:
    """MOD-120: environment of the active graphical session, so pactl reaches
    the PipeWire/Pulse server of the logged-in user (unix socket in
    $XDG_RUNTIME_DIR), not the daemon service user's (empty) server."""
    try:
        from .. import session

        return session.active_graphical_session_env()
    except Exception as exc:
        logger.warning("session env unavailable for pactl: %s", exc)
        return None


def _find_spotify_sink_input(full_output: str) -> str | None:
    """MOD-120: parse the full `pactl list sink-inputs` output block-wise and
    match on application.process.binary / application.name (both are standard
    PulseAudio/PipeWire stream properties, also present under PipeWire's
    pulse server). Returns the sink-input index or None."""
    current_id: str | None = None
    binary = ""
    name = ""

    def _flush() -> str | None:
        if current_id is not None and binary and "spotify" in binary.lower():
            return current_id
        if current_id is not None and name and "spotify" in name.lower():
            return current_id
        return None

    for line in full_output.splitlines():
        m = re.match(r"\s*Sink Input #(\d+)", line)
        if m:
            found = _flush()
            if found is not None:
                return found
            current_id = m.group(1)
            binary = ""
            name = ""
            continue
        m = re.search(r'application\.process\.binary\s*=\s*"([^"]*)"', line)
        if m:
            binary = m.group(1)
        m = re.search(r'application\.name\s*=\s*"([^"]*)"', line)
        if m:
            name = m.group(1)
    return _flush()


def set_volume(percent: int) -> dict:
    """Set the PulseAudio/PipeWire sink-input level of the Spotify process (ANF-104).

    MOD-120: runs pactl with the active session's environment (the audio server
    socket lives in the session user's $XDG_RUNTIME_DIR) and searches the full
    sink-input list by application.process.binary/application.name; the short
    output is only a supplementary hint. Returns {"ok": True} or
    {"ok": False, "error": {"code": "no_audio_server"|"no_sink_input", ...}}.
    Sources: pactl(1) (list [short], --server; short = tabular script output)
    https://man.archlinux.org/man/pactl.1 ; PipeWire stream properties
    https://docs.pipewire.org/page_man_pipewire-props_7.html"""

    def _do() -> dict:
        env = _session_env()
        try:
            subprocess.check_output(["pactl", "info"], text=True, timeout=5, env=env)
        except Exception as exc:
            logger.warning("audio server not reachable with session env: %s", exc)
            return {"ok": False, "error": {"code": "no_audio_server", "message": "Audio-Server des Sitzungsbenutzers nicht erreichbar"}}
        full = subprocess.check_output(["pactl", "list", "sink-inputs"], text=True, timeout=5, env=env)
        sink_id = _find_spotify_sink_input(full)
        if sink_id is None:
            # supplementary: the short tabular output (5th column) as an extra hint
            try:
                short = subprocess.check_output(["pactl", "list", "sink-inputs", "short"], text=True, timeout=5, env=env)
                for line in short.splitlines():
                    parts = line.split("\t")
                    if len(parts) >= 5 and "spotify" in parts[4].lower():
                        sink_id = parts[0]
                        break
            except Exception:
                pass
        if sink_id is None:
            logger.warning("no spotify sink-input found")
            return {"ok": False, "error": {"code": "no_sink_input", "message": "Kein Spotify-Sink-Input gefunden"}}
        subprocess.check_call(["pactl", "set-sink-input-volume", sink_id, f"{max(0, min(100, percent))}%"], env=env)
        return {"ok": True}

    return _safe(_do, {"ok": False, "error": {"code": "command_failed", "message": "volume failed"}})


def set_device_volume(percent: int) -> dict:
    """MOD-310: set the volume of the default output device (standard sink).

    Resolves the default sink via `pactl get-default-sink` and sets its volume
    with `pactl set-sink-volume <sink-name> <percent>%` (sink identified by its
    symbolic name, per pactl(1); the @DEFAULT_SINK@ token is the documented
    alternative). Runs pactl with the active session's environment like
    set_volume. Returns {"ok": True} or {"ok": False, "error": {...}}.
    Sources: pactl(1) get-default-sink / set-sink-volume / @DEFAULT_SINK@
    https://man.archlinux.org/man/pactl.1 ; PipeWire pactl compatibility
    https://docs.pipewire.org/page_module_protocol_pulse.html"""

    def _do() -> dict:
        env = _session_env()
        try:
            subprocess.check_output(["pactl", "info"], text=True, timeout=5, env=env)
        except Exception as exc:
            logger.warning("audio server not reachable with session env: %s", exc)
            return {"ok": False, "error": {"code": "no_audio_server", "message": "Audio-Server des Sitzungsbenutzers nicht erreichbar"}}
        sink_name = subprocess.check_output(["pactl", "get-default-sink"], text=True, timeout=5, env=env).strip()
        if not sink_name:
            return {"ok": False, "error": {"code": "no_default_sink", "message": "Kein Standard-Audiogerät gefunden"}}
        subprocess.check_call(["pactl", "set-sink-volume", sink_name, f"{max(0, min(100, percent))}%"], env=env)
        return {"ok": True}

    return _safe(_do, {"ok": False, "error": {"code": "command_failed", "message": "device_volume failed"}})


def _parse_percent(volume_line: str) -> int | None:
    """Parse the first percentage of a pactl Volume line
    ("Volume: front-left: 65536 /  42% / -8,00 dB, ...") into a 0-100 int."""
    m = re.search(r"/\s*(\d+)%", volume_line or "")
    return int(m.group(1)) if m else None


def get_volume() -> dict:
    """MOD-350: read-only current volume (percent) of the Spotify sink-input.

    Parses the full `pactl list sink-inputs` block-wise (same binary/name match
    as set_volume) and reads the first percentage of its Volume line. Runs
    pactl with the active session's environment like set_volume. Never sets
    anything. Returns {"ok": True, "percent": 0-100} or
    {"ok": False, "error": {"code": "no_audio_server"|"no_sink_input", ...}}."""

    def _do() -> dict:
        env = _session_env()
        try:
            subprocess.check_output(["pactl", "info"], text=True, timeout=5, env=env)
        except Exception as exc:
            logger.warning("audio server not reachable with session env: %s", exc)
            return {"ok": False, "error": {"code": "no_audio_server", "message": "Audio-Server des Sitzungsbenutzers nicht erreichbar"}}
        full = subprocess.check_output(["pactl", "list", "sink-inputs"], text=True, timeout=5, env=env)
        current_id: str | None = None
        binary = ""
        name = ""
        percent: int | None = None

        def _flush():
            if current_id is not None and percent is not None and ("spotify" in binary.lower() or "spotify" in name.lower()):
                return percent
            return None

        found: int | None = None
        for line in full.splitlines():
            m = re.match(r"\s*Sink Input #(\d+)", line)
            if m:
                if found is not None:
                    break
                found = _flush()
                current_id = m.group(1)
                binary = ""
                name = ""
                percent = None
                continue
            if current_id is None:
                continue
            m = re.search(r'application\.process\.binary\s*=\s*"([^"]*)"', line)
            if m:
                binary = m.group(1)
            m = re.search(r'application\.name\s*=\s*"([^"]*)"', line)
            if m:
                name = m.group(1)
            if re.match(r"\s*Volume:", line):
                percent = _parse_percent(line)
        if found is None:
            found = _flush()
        if found is None:
            logger.warning("no spotify sink-input found for get_volume")
            return {"ok": False, "error": {"code": "no_sink_input", "message": "Kein Spotify-Sink-Input gefunden"}}
        return {"ok": True, "percent": max(0, min(100, found))}

    return _safe(_do, {"ok": False, "error": {"code": "command_failed", "message": "get_volume failed"}})


def get_device_volume() -> dict:
    """MOD-350: read-only current volume (percent) of the default output device.

    Resolves the default sink via `pactl get-default-sink` and reads
    `pactl get-sink-volume <sink-name>` (first percentage of the Volume line).
    Never sets anything. Returns {"ok": True, "percent": 0-100} or
    {"ok": False, "error": {...}}."""

    def _do() -> dict:
        env = _session_env()
        try:
            subprocess.check_output(["pactl", "info"], text=True, timeout=5, env=env)
        except Exception as exc:
            logger.warning("audio server not reachable with session env: %s", exc)
            return {"ok": False, "error": {"code": "no_audio_server", "message": "Audio-Server des Sitzungsbenutzers nicht erreichbar"}}
        sink_name = subprocess.check_output(["pactl", "get-default-sink"], text=True, timeout=5, env=env).strip()
        if not sink_name:
            return {"ok": False, "error": {"code": "no_default_sink", "message": "Kein Standard-Audiogerät gefunden"}}
        out = subprocess.check_output(["pactl", "get-sink-volume", sink_name], text=True, timeout=5, env=env)
        percent = _parse_percent(out)
        if percent is None:
            return {"ok": False, "error": {"code": "unparseable_volume", "message": "Lautstärke nicht lesbar"}}
        return {"ok": True, "percent": max(0, min(100, percent))}

    return _safe(_do, {"ok": False, "error": {"code": "command_failed", "message": "get_device_volume failed"}})


# D-102: MPRIS LoopStatus values mapped to the app's loop vocabulary
_LOOP_STATUS_MAP = {"None": "off", "Track": "track", "Playlist": "playlist"}


def read_shuffle() -> bool | None:
    """D-102: MPRIS org.mpris.MediaPlayer2.Player.Shuffle (bool, read-write per the
    MPRIS spec) via the existing pydbus -> dbus-python -> CLI chain. None when
    unreadable; never raises. No official signal distinguishes Smart Shuffle from
    regular shuffle (Web API and MPRIS both expose a plain bool), so the plain
    state is reported."""
    return _safe(lambda: bool(_mpris_call("org.mpris.MediaPlayer2.Player.Shuffle")), None)


def read_loop() -> str | None:
    """D-102: MPRIS LoopStatus ("None"|"Track"|"Playlist") mapped to
    "off"|"track"|"playlist"; None when unreadable; never raises."""
    def _do():
        raw = _mpris_call("org.mpris.MediaPlayer2.Player.LoopStatus")
        if raw is None:
            return None
        return _LOOP_STATUS_MAP.get(str(raw))

    return _safe(_do, None)


def get_state() -> dict:
    def _do() -> dict:
        status = _mpris_call("org.mpris.MediaPlayer2.Player.PlaybackStatus")
        metadata = _mpris_call("org.mpris.MediaPlayer2.Player.Metadata")
        # MOD-100: with dbus_backend=cli metadata is a real dict (per-field None when
        # unparseable), so .get() works and the "'str' object has no attribute 'get'" loop is gone
        if not isinstance(metadata, dict):
            metadata = {}
        title = metadata.get("xesam:title")
        artist = metadata.get("xesam:artist")
        if isinstance(artist, list):
            artist = artist[0] if artist else None
        length_us = metadata.get("mpris:length")
        return {
            "playing": status == "Playing",
            "title": str(title) if title else None,
            "artist": str(artist) if artist else None,
            "position_ms": read_position_ms(),
            # MOD-353: total duration from mpris:length (microseconds) for the public status fallback chain
            "duration_ms": int(length_us) // 1000 if isinstance(length_us, int) and length_us > 0 else None,
            # D-102: client shuffle/loop, each read individually safe (a client without
            # the property must not break the rest of the state)
            "shuffle": read_shuffle(),
            "loop": read_loop(),
        }

    return _safe(_do, {"playing": False, "title": None, "artist": None, "position_ms": None, "duration_ms": None, "shuffle": None, "loop": None, "error": "unavailable"})
