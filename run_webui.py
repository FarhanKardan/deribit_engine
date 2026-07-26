#!/usr/bin/env python3
"""
Launch the control panel.

    python3 run_webui.py            # http://127.0.0.1:8787

Binds to loopback by default and that default matters. This panel has no
authentication, and it can start live trading and read the credential store -
exposing it on a routable interface would hand those capabilities to anyone
who can reach the port. `--host` exists for deliberate use behind an
authenticating reverse proxy or an SSH tunnel, and warns loudly when it is
used for anything other than localhost.
"""

from __future__ import annotations

import argparse
import logging
import sys

from logger import get_logger, setup_logging
from webui.bot_config import BotStore
from webui.logbuffer import BotLogBuffers, install
from webui.secrets_store import SecretsStore
from webui.server import ControlPanelApp, create_server
from webui.supervisor import BotSupervisor

LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Deribit engine control panel")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    setup_logging(module_name="webui")
    logger = get_logger("webui")

    buffers = BotLogBuffers()
    install(buffers, level=getattr(logging, args.log_level))

    supervisor = BotSupervisor(SecretsStore(), buffers)
    supervisor.start()
    app = ControlPanelApp(BotStore(), supervisor.secrets, supervisor, buffers)

    httpd = create_server(app, host=args.host, port=args.port)

    if args.host not in LOOPBACK:
        logger.warning("=" * 72)
        logger.warning(f"Bound to {args.host} - NOT loopback.")
        logger.warning("This panel has no authentication and can start live trading.")
        logger.warning("Only do this behind an authenticating proxy or an SSH tunnel.")
        logger.warning("=" * 72)

    logger.info(f"Control panel ready at http://{args.host}:{args.port}")
    logger.info("Bots start in PAPER mode; live trading needs an explicit confirmation in the UI.")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down - stopping all bots")
    finally:
        supervisor.stop_all()
        httpd.shutdown()
        supervisor.loop_thread.shutdown()
        logger.info("Control panel stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
