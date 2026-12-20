"""Daemon configuration (ANF-108): TOML file, env vars as fallback.

Search order:
  1. path from DAEMON_CONFIG environment variable
  2. ./lan-playlist-daemon.toml
  3. ~/.config/lan-playlist-daemon/config.toml
  4. environment variables (DAEMON_APP_URL, DAEMON_DEVICE_TOKEN, ...)

TOML keys: app_url, device_token, spotify_executable_path, restart_on_exit,
listener_port, heartbeat_interval_sec, waveform_latency_compensation_ms,
alsa_ring_buffer_latency_factor (D-596, optional, 0.05..1.0),
waveform_latency_mode (D-610, optional, click|passive|lazy|hybrid|active,
default active), waveform_auto_latency (D-611, optional bool, default true),
plugins_dir (PLG-ANF-006, optional path, default ~/.config/lan-playlist-daemon/plugins),
plugins_enabled (PLG-ANF-006, optional bool, default true),
allow_unsigned (PLG-ANF-006/007, optional bool, default: false when signing_pubkey
is set, otherwise true), signing_pubkey (PLG-ANF-006/007, optional ed25519 public
key hex; env fallbacks DAEMON_PLUGINS_DIR, DAEMON_PLUGINS_ENABLED,
DAEMON_ALLOW_UNSIGNED, DAEMON_SIGNING_PUBKEY).
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

REQUIRED_KEYS = ("app_url", "device_token")

# NFR-006: heartbeat default is 1 s; allowed range 0.5..30 s (float)
DEFAULT_HEARTBEAT_INTERVAL_SEC = 1.0
MIN_HEARTBEAT_INTERVAL_SEC = 0.5
MAX_HEARTBEAT_INTERVAL_SEC = 30.0

# D-538: surcharge ON TOP of the automatically estimated default-sink latency for
# device-internal, non-queryable Anteile (e.g. a wireless link); float, clamped 0..5000 ms
DEFAULT_WAVEFORM_LATENCY_COMPENSATION_MS = 0.0
MIN_WAVEFORM_LATENCY_COMPENSATION_MS = 0.0
MAX_WAVEFORM_LATENCY_COMPENSATION_MS = 5000.0

# D-596: optional override of the alsa-ring-buffer latency damping factor on Linux
# (0.05..1.0; default None -> measured value from the state file, else 0.5 calibrated).
# Env DAEMON_ALSA_RING_BUFFER_LATENCY_FACTOR; devices/linux.py reads it directly.
DEFAULT_ALSA_RING_BUFFER_LATENCY_FACTOR = None

# D-610 (P4): measurement method of the real loopback latency - one of
# click|passive|lazy|hybrid|active (default active = time-to-first-byte at monitor
# stream open, re-measured in the last 5 s before the song end); invalid/missing
# values fall back to the default (documented in spec/new.md).
LATENCY_MODES = ("click", "passive", "lazy", "hybrid", "active")
DEFAULT_WAVEFORM_LATENCY_MODE = "active"

# D-611 (P5): apply the measured real loopback latency automatically (default true) -
# true: effective latency = measured (neither the provider estimate nor
# waveform_latency_compensation_ms is added); false: legacy behavior, effective =
# provider estimate + waveform_latency_compensation_ms. Invalid/missing -> default true.
DEFAULT_WAVEFORM_AUTO_LATENCY = True

# PLG-ANF-006: plugin host settings - plugins_dir (local manual loading, DEC-1),
# plugins_enabled (default true), signing_pubkey (ed25519 hex, optional) and
# allow_unsigned (default: false when a signing_pubkey is set, otherwise true - DEC-4)
DEFAULT_PLUGINS_DIR = str(Path.home() / ".config" / "lan-playlist-daemon" / "plugins")
DEFAULT_PLUGINS_ENABLED = True
_TRUE_STRINGS = ("1", "true", "yes", "on")
_FALSE_STRINGS = ("0", "false", "no", "off")


def parse_bool_flag(raw, default: bool) -> bool:
    """D-611: bool config flag from TOML (real bool) or env (string); invalid -> default."""
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in _TRUE_STRINGS:
        return True
    if text in _FALSE_STRINGS:
        return False
    return default

DEFAULT_CONFIG_PATHS = [
    Path("lan-playlist-daemon.toml"),
    Path.home() / ".config" / "lan-playlist-daemon" / "config.toml",
]


def _fail(message: str) -> None:
    # NFR-009: startup errors are clearly red and in English
    print(f"\033[91m[daemon] ERROR: {message}\033[0m", file=sys.stderr)
    raise SystemExit(2)


def _load_toml() -> dict:
    candidates = []
    if os.environ.get("DAEMON_CONFIG"):
        candidates.append(Path(os.environ["DAEMON_CONFIG"]))
    candidates.extend(DEFAULT_CONFIG_PATHS)
    for path in candidates:
        if path.is_file():
            with path.open("rb") as fh:
                return tomllib.load(fh)
    return {}


@dataclass
class DaemonConfig:
    app_url: str
    device_token: str
    spotify_executable_path: str
    restart_on_exit: bool
    listener_port: int
    heartbeat_interval_sec: float = DEFAULT_HEARTBEAT_INTERVAL_SEC  # NFR-006
    waveform_latency_compensation_ms: float = DEFAULT_WAVEFORM_LATENCY_COMPENSATION_MS  # D-538
    alsa_ring_buffer_latency_factor: float | None = DEFAULT_ALSA_RING_BUFFER_LATENCY_FACTOR  # D-596
    waveform_latency_mode: str = DEFAULT_WAVEFORM_LATENCY_MODE  # D-610
    waveform_auto_latency: bool = DEFAULT_WAVEFORM_AUTO_LATENCY  # D-611
    plugins_dir: str = DEFAULT_PLUGINS_DIR  # PLG-ANF-006
    plugins_enabled: bool = DEFAULT_PLUGINS_ENABLED  # PLG-ANF-006
    allow_unsigned: bool = True  # PLG-ANF-006/007 (default derived in from_env)
    signing_pubkey: str | None = None  # PLG-ANF-006/007 (ed25519 public key, hex)

    @classmethod
    def from_env(cls) -> "DaemonConfig":
        toml_cfg = _load_toml()

        def get(key: str, env_key: str, default=None):
            if key in toml_cfg:
                return toml_cfg[key]
            return os.environ.get(env_key, default)

        app_url = get("app_url", "DAEMON_APP_URL")
        device_token = get("device_token", "DAEMON_DEVICE_TOKEN")
        missing = [k for k, v in (("app_url", app_url), ("device_token", device_token)) if not v]
        if missing:
            _fail(
                f"missing required config keys: {', '.join(missing)} "
                "(set them in the TOML config or via DAEMON_APP_URL/DAEMON_DEVICE_TOKEN; ANF-108)"
            )
        restart_raw = get("restart_on_exit", "DAEMON_RESTART_ON_EXIT", "1")
        raw_interval = get("heartbeat_interval_sec", "DAEMON_HEARTBEAT_INTERVAL_SEC", DEFAULT_HEARTBEAT_INTERVAL_SEC)
        try:
            heartbeat_interval_sec = float(raw_interval)
        except (TypeError, ValueError):
            _fail(
                f"heartbeat_interval_sec must be a number between {MIN_HEARTBEAT_INTERVAL_SEC} and "
                f"{MAX_HEARTBEAT_INTERVAL_SEC} seconds, got {raw_interval!r} (ANF-108)"
            )
        if not (MIN_HEARTBEAT_INTERVAL_SEC <= heartbeat_interval_sec <= MAX_HEARTBEAT_INTERVAL_SEC):
            _fail(
                f"heartbeat_interval_sec {heartbeat_interval_sec} outside allowed range "
                f"{MIN_HEARTBEAT_INTERVAL_SEC}..{MAX_HEARTBEAT_INTERVAL_SEC} s (ANF-108)"
            )
        # D-538: optional surcharge over the auto-estimated sink latency; float, clamped
        # to 0..5000 ms (a clamp, not a startup error); non-numeric falls back to the default
        raw_latency = get(
            "waveform_latency_compensation_ms", "DAEMON_WAVEFORM_LATENCY_COMPENSATION_MS", DEFAULT_WAVEFORM_LATENCY_COMPENSATION_MS
        )
        try:
            waveform_latency_compensation_ms = float(raw_latency)
        except (TypeError, ValueError):
            waveform_latency_compensation_ms = DEFAULT_WAVEFORM_LATENCY_COMPENSATION_MS
        waveform_latency_compensation_ms = min(
            MAX_WAVEFORM_LATENCY_COMPENSATION_MS,
            max(MIN_WAVEFORM_LATENCY_COMPENSATION_MS, waveform_latency_compensation_ms),
        )
        # D-596: optional alsa-ring-buffer damping factor override (0.05..1.0); None ->
        # the devices/linux.py provider resolves measured-cache -> calibrated default.
        # A TOML/env value is propagated to the env var so the provider picks it up.
        raw_factor = get("alsa_ring_buffer_latency_factor", "DAEMON_ALSA_RING_BUFFER_LATENCY_FACTOR", None)
        alsa_factor: float | None = None
        if raw_factor is not None and str(raw_factor) != "":
            try:
                alsa_factor = min(1.0, max(0.05, float(raw_factor)))
            except (TypeError, ValueError):
                alsa_factor = None
        # D-610: measurement method of the real loopback latency; invalid -> default
        raw_mode = get("waveform_latency_mode", "DAEMON_WAVEFORM_LATENCY_MODE", DEFAULT_WAVEFORM_LATENCY_MODE)
        waveform_latency_mode = str(raw_mode).strip().lower() if raw_mode is not None else DEFAULT_WAVEFORM_LATENCY_MODE
        if waveform_latency_mode not in LATENCY_MODES:
            waveform_latency_mode = DEFAULT_WAVEFORM_LATENCY_MODE
        # D-611: auto-apply of the measured loopback latency (bool flag, default true)
        raw_auto = get("waveform_auto_latency", "DAEMON_WAVEFORM_AUTO_LATENCY", DEFAULT_WAVEFORM_AUTO_LATENCY)
        waveform_auto_latency = parse_bool_flag(raw_auto, DEFAULT_WAVEFORM_AUTO_LATENCY)
        # PLG-ANF-006/007: plugin host settings (TOML key + env fallback, analog to the
        # existing keys); allow_unsigned defaults to false when a signing_pubkey is set
        signing_pubkey = get("signing_pubkey", "DAEMON_SIGNING_PUBKEY", None)
        signing_pubkey = str(signing_pubkey).strip() if signing_pubkey else None
        raw_allow_unsigned = get("allow_unsigned", "DAEMON_ALLOW_UNSIGNED", None)
        if raw_allow_unsigned is None:
            allow_unsigned = signing_pubkey is None  # DEC-4: no key -> unsigned allowed (LAN trust anchor)
        else:
            allow_unsigned = parse_bool_flag(raw_allow_unsigned, signing_pubkey is None)
        return cls(
            app_url=str(app_url).rstrip("/"),
            device_token=str(device_token),
            spotify_executable_path=str(get("spotify_executable_path", "DAEMON_SPOTIFY_EXECUTABLE_PATH", "") or ""),
            restart_on_exit=str(restart_raw) in ("1", "true", "True", "yes"),
            listener_port=int(get("listener_port", "DAEMON_LISTENER_PORT", 9753)),
            heartbeat_interval_sec=heartbeat_interval_sec,
            waveform_latency_compensation_ms=waveform_latency_compensation_ms,
            alsa_ring_buffer_latency_factor=alsa_factor,
            waveform_latency_mode=waveform_latency_mode,
            waveform_auto_latency=waveform_auto_latency,
            plugins_dir=str(get("plugins_dir", "DAEMON_PLUGINS_DIR", DEFAULT_PLUGINS_DIR) or DEFAULT_PLUGINS_DIR),
            plugins_enabled=parse_bool_flag(get("plugins_enabled", "DAEMON_PLUGINS_ENABLED", DEFAULT_PLUGINS_ENABLED), DEFAULT_PLUGINS_ENABLED),
            allow_unsigned=allow_unsigned,
            signing_pubkey=signing_pubkey,
        )
