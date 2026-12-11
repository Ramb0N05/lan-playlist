"""Daemon entrypoint (ANF-100, ANF-108, ANF-112).

Runs outside the app container directly on the playback PC. Platform code
is selected via sys.platform without duplicating logic (ANF-100).
"""

from __future__ import annotations

import asyncio
import logging
import sys

from .config import DaemonConfig
from .version import get_version

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("daemon")


def load_platform_modules():
    """Select control/devices modules per sys.platform (ANF-100)."""
    if sys.platform == "win32":
        from .control import windows as control
        from .devices import windows as devices
    else:
        from .control import linux as control
        from .devices import linux as devices
    return control, devices


async def run() -> None:
    config = DaemonConfig.from_env()
    control, devices = load_platform_modules()

    from . import supervisor
    from .heartbeat import heartbeat_loop
    from .listener import create_listener

    import uvicorn

    app = create_listener(config, control, devices)
    server_config = uvicorn.Config(app, host="0.0.0.0", port=config.listener_port, log_level="warning")
    server = uvicorn.Server(server_config)

    async def supervision_loop() -> None:
        while True:
            supervisor.supervise_tick(config)
            await asyncio.sleep(10)

    logger.info("daemon starting on port %s (platform=%s, version=%s)", config.listener_port, sys.platform, get_version())
    await asyncio.gather(
        server.serve(),
        supervision_loop(),
        heartbeat_loop(config, control, devices, lambda: supervisor.supervise_tick(config)),
    )


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("daemon stopped")


if __name__ == "__main__":
    main()
