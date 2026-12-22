"""Логирование в файлы.

Ротацию сервис НЕ делает — этим занимается logrotate (см. deploy/logrotate.conf).
WatchedFileHandler сам переоткрывает файл, если logrotate его переименовал/пересоздал,
поэтому ни копирования с обрезкой (copytruncate), ни сигналов сервису не нужно.

Файлы:
  webhook-splitter.log        — всё от уровня logging.level и выше
  webhook-splitter.error.log  — только ERROR/CRITICAL (недоставленные webhook, падения)
"""
from __future__ import annotations

import logging
import sys
from logging.handlers import WatchedFileHandler

from .config import Settings

LOG_FILE = "webhook-splitter.log"
ERROR_FILE = "webhook-splitter.error.log"

_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S%z"


def setup_logging(settings: Settings) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(_FORMAT, _DATEFMT)

    handlers: list[logging.Handler] = []

    main_file = WatchedFileHandler(settings.log_dir / LOG_FILE, encoding="utf-8")
    handlers.append(main_file)

    error_file = WatchedFileHandler(settings.log_dir / ERROR_FILE, encoding="utf-8")
    error_file.setLevel(logging.ERROR)
    handlers.append(error_file)

    if settings.log_console:
        handlers.append(logging.StreamHandler(sys.stdout))

    root = logging.getLogger()
    root.handlers.clear()
    level = logging.getLevelName(settings.log_level)
    root.setLevel(min(level, logging.ERROR) if settings.system_webhook else level)
    for handler in handlers:
        handler.setLevel(max(level, handler.level))
        handler.setFormatter(formatter)
        root.addHandler(handler)

    # Шумные библиотечные логгеры: нужны только предупреждения и ошибки.
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
