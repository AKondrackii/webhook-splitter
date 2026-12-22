"""Запуск: python -m splitter --config config/config.yaml"""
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
    # auto_decompress=False: тело (в т.ч. gzip) пересылается байт-в-байт вместе
    # с исходным Content-Encoding, а подпись считается по тем же байтам.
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
        log.info("webhook-splitter %s слушает %s:%d, webhook-ов: %d",
                 __version__, settings.host, settings.port, len(hooks))
        if notifications is not None:
            notifications.startup(len(hooks))
        await stop.wait()
        log.info("Получен сигнал остановки, завершаюсь...")
    finally:
        await runner.cleanup()
    log.info("Остановлен")


async def run(settings: Settings) -> int:
    try:
        setup_logging(settings)
    except OSError as e:
        message = f"Не удалось настроить логи: {e}"
        print(message, file=sys.stderr)
        async with Notifications(settings) as notifications:
            notifications.error(message)
        return 1

    async with Notifications(settings) as notifications:
        try:
            hooks = load_hooks(settings)
            await serve(settings, hooks, notifications)
        except ConfigError as e:
            print(f"Ошибка конфигурации: {e}", file=sys.stderr)
            log.error("Ошибка конфигурации webhook-ов")
            return 2
        except Exception as e:
            log.critical("Сервис аварийно остановлен: %s", type(e).__name__, exc_info=True)
            return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="webhook-splitter", description="Webhook splitter / fan-out")
    parser.add_argument("-c", "--config", default="config/config.yaml", type=Path,
                        help="путь к config.yaml (по умолчанию config/config.yaml)")
    parser.add_argument("--check", action="store_true", help="проверить конфигурацию и выйти")
    args = parser.parse_args()

    try:
        if not args.check:
            return asyncio.run(run(load_settings(args.config)))
        settings, hooks = load_config(args.config)
        create_app(settings, hooks, log_routes=False)
    except ConfigError as e:
        print(f"Ошибка конфигурации: {e}", file=sys.stderr)
        return 2

    print(f"Конфигурация корректна: {len(hooks)} webhook(ов)")
    for h in hooks:
        print(f"  {h.name}: {'/'.join(h.methods)} {h.path} -> {', '.join(o.name for o in h.outputs) or '(нет outputs)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
