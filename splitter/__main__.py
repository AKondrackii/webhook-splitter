"""Run with python -m splitter --config config/config.yaml."""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

from aiohttp import web

from . import __version__
from .config import ConfigError, Hook, Settings, load_config, load_hooks, load_settings
from .logging_setup import setup_logging
from .notifications import Notifications
from .server import create_app

log = logging.getLogger("splitter")


async def serve(settings: Settings, hooks: list[Hook], notifications: Notifications | None = None) -> None:
    app = create_app(settings, hooks)
    # auto_decompress=False preserves the raw body (including gzip) and its
    # original Content-Encoding. The signature is calculated over the same bytes.
    runner = web.AppRunner(app, access_log=None, auto_decompress=False)
    await runner.setup()
    try:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # Windows
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        await web.TCPSite(runner, settings.host, settings.port, backlog=1024).start()
        log.info("webhook-splitter %s listening on %s:%d, webhooks: %d",
                 __version__, settings.host, settings.port, len(hooks))
        if notifications is not None:
            notifications.startup(len(hooks))
        await stop.wait()
        log.info("Shutdown signal received, stopping...")
    finally:
        await runner.cleanup()
    log.info("Stopped")


async def run(settings: Settings) -> int:
    try:
        setup_logging(settings)
    except OSError as e:
        message = f"Failed to configure logging: {e}"
        print(message, file=sys.stderr)
        async with Notifications(settings) as notifications:
            notifications.error(message)
        return 1

    async with Notifications(settings) as notifications:
        try:
            hooks = load_hooks(settings)
            await serve(settings, hooks, notifications)
        except ConfigError as e:
            print(f"Configuration error: {e}", file=sys.stderr)
            log.error("Webhook configuration error")
            return 2
        except Exception as e:
            log.critical("Service crashed: %s", type(e).__name__, exc_info=True)
            return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="webhook-splitter", description="Webhook splitter / fan-out")
    parser.add_argument("-c", "--config", default="config/config.yaml", type=Path,
                        help="path to config.yaml (default: config/config.yaml)")
    parser.add_argument("--check", action="store_true", help="validate configuration and exit")
    args = parser.parse_args()

    try:
        if not args.check:
            return asyncio.run(run(load_settings(args.config)))
        settings, hooks = load_config(args.config)
        create_app(settings, hooks, log_routes=False)
    except ConfigError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 2

    print(f"Configuration valid: {len(hooks)} webhook(s)")
    for h in hooks:
        print(f"  {h.name}: {'/'.join(h.methods)} {h.path} -> {', '.join(o.name for o in h.outputs) or '(no outputs)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
