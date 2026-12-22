"""Фоновые HTTP-уведомления о запуске и ошибках сервиса."""
from __future__ import annotations

import asyncio
import logging
import socket
import threading
from datetime import datetime, timezone
from functools import partial
from typing import Any

import aiohttp

from . import __version__
from .config import NotificationWebhook, Settings

log = logging.getLogger("splitter.notifications")


class Notifications(logging.Handler):
    def __init__(self, settings: Settings) -> None:
        super().__init__(logging.ERROR)
        self.settings = settings
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
        self._loop = asyncio.get_running_loop()
        self._thread = threading.get_ident()
        self._hostname = socket.gethostname()
        self._worker: asyncio.Task[None] | None = None
        self._dropped = 0

    async def __aenter__(self) -> Notifications:
        if self.settings.system_webhook is not None:
            self._worker = asyncio.create_task(self._send(self.settings.system_webhook), name="notifications")
            logging.getLogger().addHandler(self)
        return self

    async def __aexit__(self, *_: Any) -> None:
        logging.getLogger().removeHandler(self)
        if self._worker is not None:
            await asyncio.sleep(0)
            try:
                await asyncio.wait_for(self._queue.join(), timeout=5)
            except asyncio.TimeoutError:
                log.warning("Не удалось отправить все уведомления до остановки")
            finally:
                self._worker.cancel()
                await asyncio.gather(self._worker, return_exceptions=True)
        if self._dropped:
            log.warning("Пропущено уведомлений из-за переполнения очереди: %d", self._dropped)
        self.close()

    def _enqueue(self, event: str, message: str, **fields: Any) -> None:
        if self.settings.system_webhook is None:
            return
        payload = {
            "event": event,
            "service": "webhook-splitter",
            "version": __version__,
            "hostname": self._hostname,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "message": message,
            **fields,
        }
        try:
            self._queue.put_nowait(payload)
        except asyncio.QueueFull:
            self._dropped += 1
            if self._dropped == 1:
                log.warning("Очередь уведомлений переполнена")

    def startup(self, hooks_count: int) -> None:
        self._enqueue(
            "startup", "Сервис запущен",
            host=self.settings.host, port=self.settings.port, hooks_count=hooks_count,
        )

    def error(self, message: str, *, level: str = "ERROR", logger: str = "splitter") -> None:
        self._enqueue("error", message, level=level, logger=logger)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == log.name:
            return
        message = record.getMessage()
        if threading.get_ident() == self._thread:
            self.error(message, level=record.levelname, logger=record.name)
        else:
            self._loop.call_soon_threadsafe(
                partial(self.error, message, level=record.levelname, logger=record.name),
            )

    async def _send(self, webhook: NotificationWebhook) -> None:
        headers = {"X-Webhook-Source": "webhook-splitter"}
        if webhook.token:
            headers["Authorization"] = f"Bearer {webhook.token}"
        async with aiohttp.ClientSession(headers=headers, cookie_jar=aiohttp.DummyCookieJar()) as session:
            while True:
                payload = await self._queue.get()
                try:
                    async with session.post(
                        webhook.url, json=payload, allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=webhook.timeout),
                    ) as response:
                        if not 200 <= response.status < 300:
                            log.warning("Уведомление %s не доставлено: HTTP %d", payload["event"], response.status)
                except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError) as exc:
                    log.warning("Уведомление %s не доставлено: %s", payload["event"], type(exc).__name__)
                finally:
                    self._queue.task_done()
