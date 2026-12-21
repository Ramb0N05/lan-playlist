"""Daemon entrypoint (ANF-100, ANF-108, ANF-112).

Runs outside the app container directly on the playback PC. Platform code
is selected via sys.platform without duplicating logic (ANF-100).
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from .config import DaemonConfig
from .version import get_version

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("daemon")


def silence_heartbeat_http_logging() -> None:
    """MOD-362: httpx/httpcore log every request on INFO, so each heartbeat beat
    would add a line to the daemon log. Warnings and errors stay visible."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def load_platform_modules():
    """Select control/devices modules per sys.platform (ANF-100)."""
    if sys.platform == "win32":
        from .control import windows as control
        from .devices import windows as devices
    else:
        from .control import linux as control
        from .devices import linux as devices
    return control, devices


def dbus_backend_name(control) -> str:
    """MOD-030: name of the active D-Bus variant for status/metadata, position
    chain and control commands (logged at startup)."""
    detector = getattr(control, "detect_dbus_backend", None)
    if detector is None:
        return "n/a (platform without D-Bus)"
    return detector() or "none"


async def run() -> None:
    config = DaemonConfig.from_toml()
    silence_heartbeat_http_logging()  # MOD-362: no per-beat httpx lines in the daemon log
    control, devices = load_platform_modules()
    # D-596 + D-621: a configured alsa-ring-buffer latency factor (TOML only) is
    # handed to the Linux devices provider explicitly - no environment variable
    if config.alsa_ring_buffer_latency_factor is not None:
        alsa_setter = getattr(devices, "set_alsa_ring_buffer_latency_factor", None)
        if alsa_setter is not None:
            alsa_setter(config.alsa_ring_buffer_latency_factor)

    from . import supervisor
    from .heartbeat import close_http_client, heartbeat_loop
    from .listener import create_listener
    from .logbuffer import LogRingBuffer

    import uvicorn

    # MOD-130: ring buffer on the root logger; the device token is redacted so it
    # is never logged and never transported with the heartbeat
    log_buffer = LogRingBuffer(secrets=(config.device_token,))
    logging.getLogger().addHandler(log_buffer)

    # D-471: loopback capture for daemon-mode waveforms; started lazily on the first
    # waveform_record_requested from the backend (own thread, lazy audio import)
    from .capture import WaveformCapture
    from .latency_probe import LatencyProbe

    # PLG-ANF-005/006: plugin host initialized before listener/heartbeat; scan loads
    # every package under plugins_dir (manual loading, DEC-1) unless disabled
    from .plugin_host import PluginHost

    plugin_host = None
    if getattr(config, "plugins_enabled", True):
        plugin_host = PluginHost(
            getattr(config, "plugins_dir", None) or str(Path.home() / ".config" / "lan-playlist-daemon" / "plugins"),
            enabled=True,
            allow_unsigned=getattr(config, "allow_unsigned", True),
            signing_pubkey=getattr(config, "signing_pubkey", None),
        )
        loaded = plugin_host.scan()
        logger.info("plugin host: %d plugin(s) loaded from %s", len(loaded), plugin_host.plugins_dir)
        # PLG-ANF-013: bridge plugin state into the analysis API - per-plugin config
        # (state.json overrides manifest config_defaults) and the enabled check for
        # builtin detectors
        from .analysis import api as _analysis_api

        _analysis_api.set_plugin_config_provider(plugin_host.plugin_config)
        _analysis_api.set_builtin_enabled_provider(plugin_host.builtin_enabled)

    capture = WaveformCapture(control)
    # D-610 (P4): real loopback latency measurement, method from the config
    # (waveform_latency_mode, default active); measured values are cached in
    # latency_state.json and used at the song end (tail drain) and - with
    # waveform_auto_latency - as the effective output latency (D-611)
    latency_probe = LatencyProbe(mode=config.waveform_latency_mode)
    app = create_listener(config, control, devices, capture=capture, plugin_host=plugin_host)  # D-516 + PLG-ANF-008
    server_config = uvicorn.Config(app, host="0.0.0.0", port=config.listener_port, log_level="warning")
    server = uvicorn.Server(server_config)

    async def supervision_loop() -> None:
        while True:
            supervisor.supervise_tick(config)
            await asyncio.sleep(10)

    logger.info(
        "daemon starting on port %s (platform=%s, version=%s, dbus_backend=%s)",
        config.listener_port, sys.platform, get_version(), dbus_backend_name(control),
    )
    try:
        await asyncio.gather(
            server.serve(),
            supervision_loop(),
            heartbeat_loop(config, control, devices, lambda: supervisor.supervise_tick(config), log_buffer=log_buffer, capture=capture, latency_probe=latency_probe, plugin_host=plugin_host),
        )
    finally:
        await close_http_client()  # D-516: close the persistent heartbeat client on shutdown


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("daemon stopped")


if __name__ == "__main__":
    main()
