"""Загрузка и валидация конфигурации (YAML).

* config.yaml          — глобальные настройки сервиса;
* webhooks/<имя>.yaml  — один файл = один входящий webhook + список выходных.

В любом строковом значении можно использовать ``${ENV_VAR}`` или
``${ENV_VAR:-значение по умолчанию}`` — так секреты не попадают в файлы.
"""
from __future__ import annotations

import logging
import math
import os
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .signing import ALGORITHMS, ENCODINGS, Signing

log = logging.getLogger("splitter.config")

HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
RESERVED_PATHS = {"/healthz"}


class ConfigError(Exception):
    """Ошибка в конфигурации (сообщение рассчитано на человека)."""


# --------------------------------------------------------------------------- #
# Модель
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5          # всего попыток, включая первую
    initial_delay: float = 1.0     # пауза перед 2-й попыткой, сек
    backoff_factor: float = 2.0    # множитель паузы после каждой неудачи
    max_delay: float = 60.0        # потолок паузы, сек
    jitter: float = 0.2            # случайный разброс паузы ±20 %
    retry_statuses: tuple[int, ...] = (408, 425, 429, 500, 502, 503, 504)

    def delay_for(self, failed_attempt: int) -> float:
        if not self.initial_delay or not self.max_delay:
            return 0.0
        try:
            base = min(self.initial_delay * self.backoff_factor ** (failed_attempt - 1), self.max_delay)
        except OverflowError:
            base = self.max_delay
        return min(base * (1 + random.uniform(-self.jitter, self.jitter)), self.max_delay)


@dataclass(frozen=True)
class Output:
    name: str
    url: str
    method: str | None             # None = тот же метод, что и во входящем
    timeout: float
    retry: RetryPolicy
    signing: Signing | None
    headers_add: dict[str, str]
    headers_remove: tuple[str, ...]
    forward_query: bool

    @property
    def target(self) -> str:
        """scheme://host — для логов (путь/query могут содержать токены)."""
        parts = urlsplit(self.url)
        return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}"


@dataclass(frozen=True)
class Hook:
    name: str
    path: str
    methods: tuple[str, ...]
    response_status: int
    signing: Signing | None        # проверка подписи входящего запроса
    outputs: tuple[Output, ...]
    source: Path


@dataclass(frozen=True)
class NotificationWebhook:
    url: str
    timeout: float = 5.0
    token: str = field(default="", repr=False)


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    max_body_bytes: int
    max_concurrent_requests: int
    max_pending_deliveries: int
    shutdown_timeout: float
    log_dir: Path
    log_level: str
    log_console: bool
    webhooks_dir: Path
    default_timeout: float
    default_retry: RetryPolicy
    system_webhook: NotificationWebhook | None = None


# --------------------------------------------------------------------------- #
# Хелперы
# --------------------------------------------------------------------------- #
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", re.ASCII)
_HEADER_CONTROL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def repl(m: re.Match[str]) -> str:
            name, default = m.group(1), m.group(2)
            found = os.environ.get(name)
            if found is not None and (found or default is None):
                return found
            if default is not None:
                return default
            raise ConfigError(f"переменная окружения {name} не задана")
        return _ENV_RE.sub(repl, value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, UnicodeError) as e:
        raise ConfigError(f"{path}: не удалось прочитать файл: {e}") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: ошибка синтаксиса YAML: {e}") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: корень файла должен быть словарём")
    try:
        return _expand_env(data)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from e


def _check_keys(raw: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(map(str, set(raw) - allowed))
    if unknown:
        raise ConfigError(
            f"{where}: неизвестные поля: {', '.join(unknown)} "
            f"(допустимые: {', '.join(sorted(allowed))})"
        )


def _typed(raw: dict[str, Any], key: str, default: Any, typ: type, where: str) -> Any:
    if key not in raw or raw[key] is None:
        return default
    value = raw[key]
    try:
        if typ is bool and isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        if typ in (int, float) and not isinstance(value, bool) and isinstance(value, (str, typ, int)):
            value = typ(value)
    except (ValueError, OverflowError):
        raise ConfigError(f"{where}: поле '{key}' должно быть типа {typ.__name__}") from None
    if not isinstance(value, typ) or (typ is not bool and isinstance(value, bool)):
        raise ConfigError(f"{where}: поле '{key}' должно быть типа {typ.__name__}")
    if typ is float and not math.isfinite(value):
        raise ConfigError(f"{where}: поле '{key}' должно быть конечным числом")
    return value


def _validate_header_name(name: Any, where: str) -> None:
    if not isinstance(name, str) or not _HEADER_NAME_RE.fullmatch(name):
        raise ConfigError(f"{where}: недопустимое имя HTTP-заголовка")


def _resolve(base: Path, value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


# --------------------------------------------------------------------------- #
# Разбор секций
# --------------------------------------------------------------------------- #
_RETRY_KEYS = {"max_attempts", "initial_delay", "backoff_factor", "max_delay", "jitter", "retry_statuses"}


def _parse_retry(raw: Any, base: RetryPolicy, where: str) -> RetryPolicy:
    if raw is None:
        return base
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: 'retry' должен быть словарём")
    _check_keys(raw, _RETRY_KEYS, where)
    statuses = raw.get("retry_statuses", list(base.retry_statuses))
    if not isinstance(statuses, list) or not all(type(s) is int and 100 <= s <= 599 for s in statuses):
        raise ConfigError(f"{where}: 'retry_statuses' должен быть списком HTTP-статусов (100..599)")
    policy = RetryPolicy(
        max_attempts=_typed(raw, "max_attempts", base.max_attempts, int, where),
        initial_delay=_typed(raw, "initial_delay", base.initial_delay, float, where),
        backoff_factor=_typed(raw, "backoff_factor", base.backoff_factor, float, where),
        max_delay=_typed(raw, "max_delay", base.max_delay, float, where),
        jitter=_typed(raw, "jitter", base.jitter, float, where),
        retry_statuses=tuple(statuses),
    )
    if policy.max_attempts < 1:
        raise ConfigError(f"{where}: max_attempts должен быть >= 1")
    if policy.initial_delay < 0 or policy.max_delay < 0:
        raise ConfigError(f"{where}: задержки не могут быть отрицательными")
    if policy.backoff_factor < 1:
        raise ConfigError(f"{where}: backoff_factor должен быть >= 1")
    if not 0 <= policy.jitter < 1:
        raise ConfigError(f"{where}: jitter должен быть в диапазоне [0, 1)")
    return policy


_SIGNING_KEYS = {"secret", "signature_header", "signature_algorithm", "signature_prefix", "signature_encoding"}


def _parse_signing(raw: dict[str, Any], where: str, default_header: str | None) -> Signing | None:
    """Плоские поля secret / signature_* → Signing (или None, если secret нет)."""
    if "secret" not in raw or raw["secret"] is None:
        extra = (_SIGNING_KEYS - {"secret"}) & set(raw)
        if extra:
            raise ConfigError(f"{where}: {', '.join(sorted(extra))} указаны без 'secret'")
        return None
    secret = raw["secret"]
    if not isinstance(secret, str) or not secret.strip():
        raise ConfigError(f"{where}: 'secret' должен быть непустой строкой (проверьте ${{ENV_VAR}})")
    header = _typed(raw, "signature_header", default_header, str, where)
    if not header:
        raise ConfigError(f"{where}: нужен 'signature_header'")
    _validate_header_name(header, where)
    algorithm = str(_typed(raw, "signature_algorithm", "sha256", str, where)).lower()
    if algorithm not in ALGORITHMS:
        raise ConfigError(f"{where}: signature_algorithm должен быть одним из {', '.join(ALGORITHMS)}")
    encoding = str(_typed(raw, "signature_encoding", "hex", str, where)).lower()
    if encoding not in ENCODINGS:
        raise ConfigError(f"{where}: signature_encoding должен быть одним из {', '.join(ENCODINGS)}")
    prefix = _typed(raw, "signature_prefix", f"{algorithm}=", str, where)
    if _HEADER_CONTROL_RE.search(prefix):
        raise ConfigError(f"{where}: 'signature_prefix' содержит недопустимый символ")
    return Signing(secret=secret, header=header, algorithm=algorithm, prefix=prefix, encoding=encoding)


_OUT_KEYS = _SIGNING_KEYS | {
    "name", "enabled", "url", "method", "timeout", "retry", "headers", "remove_headers", "forward_query",
}


def _parse_http_url(raw: dict[str, Any], where: str) -> str:
    url = raw.get("url")
    if not isinstance(url, str):
        raise ConfigError(f"{where}: не задан 'url'")
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0:
            raise ValueError
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
            raise ValueError
    except ValueError:
        raise ConfigError(f"{where}: 'url' должен быть вида http(s)://host[:port]/path") from None
    return url


def _parse_output(raw: Any, idx: int, settings_timeout: float, settings_retry: RetryPolicy, where: str) -> Output | None:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: каждый элемент outputs должен быть словарём")
    name = _typed(raw, "name", f"output{idx}", str, where)
    where = f"{where} (output '{name}')"
    _check_keys(raw, _OUT_KEYS, where)
    if not _typed(raw, "enabled", True, bool, where):
        return None

    url = _parse_http_url(raw, where)

    method = raw.get("method")
    if method is not None:
        method = str(method).upper()
        if method not in HTTP_METHODS:
            raise ConfigError(f"{where}: method должен быть одним из {', '.join(HTTP_METHODS)}")

    headers = raw.get("headers")
    if headers is None:
        headers = {}
    if not isinstance(headers, dict):
        raise ConfigError(f"{where}: 'headers' должен быть словарём 'Имя: значение'")
    remove = raw.get("remove_headers")
    if remove is None:
        remove = []
    if not isinstance(remove, list):
        raise ConfigError(f"{where}: 'remove_headers' должен быть списком")
    for header in (*headers, *remove):
        _validate_header_name(header, where)
    headers = {k: str(v) for k, v in headers.items()}
    if any(_HEADER_CONTROL_RE.search(value) for value in headers.values()):
        raise ConfigError(f"{where}: 'headers' содержит недопустимое значение HTTP-заголовка")

    timeout = _typed(raw, "timeout", settings_timeout, float, where)
    if timeout <= 0:
        raise ConfigError(f"{where}: timeout должен быть > 0")

    return Output(
        name=name,
        url=url,
        method=method,
        timeout=timeout,
        retry=_parse_retry(raw.get("retry"), settings_retry, where),
        signing=_parse_signing(raw, where, default_header="X-Webhook-Signature"),
        headers_add=headers,
        headers_remove=tuple(remove),
        forward_query=_typed(raw, "forward_query", True, bool, where),
    )


_HOOK_KEYS = _SIGNING_KEYS | {"enabled", "path", "methods", "response_status", "outputs"}


def _parse_hook(path: Path, settings: Settings) -> Hook | None:
    raw = _load_yaml(path)
    where = str(path)
    _check_keys(raw, _HOOK_KEYS, where)
    if not _typed(raw, "enabled", True, bool, where):
        log.info("%s: enabled=false, пропускаю", path.name)
        return None

    hook_path = raw.get("path")
    if not isinstance(hook_path, str) or not hook_path.startswith("/") or re.search(r"[?#\s\x00-\x1f\x7f]", hook_path):
        raise ConfigError(f"{where}: 'path' должен начинаться с '/' и не содержать пробелов, query или фрагмента")
    if hook_path in RESERVED_PATHS:
        raise ConfigError(f"{where}: путь {hook_path} зарезервирован сервисом")

    methods = raw.get("methods", ["POST"])
    if not isinstance(methods, list) or not methods:
        raise ConfigError(f"{where}: 'methods' должен быть непустым списком")
    methods = tuple(dict.fromkeys(str(m).upper() for m in methods))
    bad = [m for m in methods if m not in HTTP_METHODS]
    if bad:
        raise ConfigError(f"{where}: неподдерживаемые методы: {', '.join(bad)}")

    response_status = _typed(raw, "response_status", 202, int, where)
    if not 200 <= response_status < 300:
        raise ConfigError(f"{where}: response_status должен быть 2xx")

    raw_outputs = raw.get("outputs")
    if not isinstance(raw_outputs, list) or not raw_outputs:
        raise ConfigError(f"{where}: 'outputs' должен быть непустым списком")
    outputs: list[Output] = []
    for i, item in enumerate(raw_outputs, start=1):
        out = _parse_output(item, i, settings.default_timeout, settings.default_retry, where)
        if out is not None:
            outputs.append(out)
    names = [o.name for o in outputs]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ConfigError(f"{where}: повторяющиеся имена outputs: {', '.join(dupes)}")

    return Hook(
        name=path.stem,
        path=hook_path,
        methods=methods,
        response_status=response_status,
        signing=_parse_signing(raw, where, default_header=None),
        outputs=tuple(outputs),
        source=path,
    )


_SERVER_KEYS = {
    "host", "port", "max_body_size_mb", "max_concurrent_requests", "max_pending_deliveries", "shutdown_timeout",
}
_LOGGING_KEYS = {"dir", "level", "console"}
_DEFAULTS_KEYS = {"timeout", "retry"}
_ROOT_KEYS = {"server", "logging", "defaults", "webhooks_dir", "notifications"}


def _section(raw: dict[str, Any], key: str, allowed: set[str]) -> dict[str, Any]:
    section = raw.get(key)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError(f"config: секция '{key}' должна быть словарём")
    _check_keys(section, allowed, f"config: секция '{key}'")
    return section


def _parse_system_webhook(raw: dict[str, Any]) -> NotificationWebhook | None:
    section = {
        "enabled": os.environ.get("SYSTEM_WEBHOOK_ENABLED", "false"),
        "url": os.environ.get("SYSTEM_WEBHOOK_URL", ""),
        "token": os.environ.get("SYSTEM_WEBHOOK_TOKEN", ""),
        "timeout": os.environ.get("SYSTEM_WEBHOOK_TIMEOUT", "5"),
        **_section(raw, "system", {"enabled", "url", "timeout", "token"}),
    }
    where = "notifications.system"
    if not _typed(section, "enabled", False, bool, where):
        return None
    timeout = _typed(section, "timeout", 5.0, float, where)
    if timeout <= 0:
        raise ConfigError(f"{where}: timeout должен быть > 0")
    token = _typed(section, "token", "", str, where)
    if any(ord(char) < 33 or ord(char) > 126 for char in token):
        raise ConfigError(f"{where}: token содержит недопустимые символы")
    return NotificationWebhook(url=_parse_http_url(section, where), timeout=timeout, token=token)


def load_settings(path: Path) -> Settings:
    path = path.resolve()
    raw = _load_yaml(path)
    _check_keys(raw, _ROOT_KEYS, str(path))
    server = _section(raw, "server", _SERVER_KEYS)
    logging_ = _section(raw, "logging", _LOGGING_KEYS)
    defaults = _section(raw, "defaults", _DEFAULTS_KEYS)
    notifications = _section(raw, "notifications", {"system"})
    base = path.parent

    level = str(_typed(logging_, "level", "INFO", str, "logging")).upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ConfigError(f"{path}: неизвестный logging.level: {level}")
    port = _typed(server, "port", 8080, int, "server")
    if not 1 <= port <= 65535:
        raise ConfigError(f"{path}: server.port вне диапазона 1..65535")

    default_timeout = _typed(defaults, "timeout", 10.0, float, "defaults")
    if default_timeout <= 0:
        raise ConfigError(f"{path}: defaults.timeout должен быть > 0")

    max_body_mb = _typed(server, "max_body_size_mb", 10.0, float, "server")
    max_body_size = max_body_mb * 1024 * 1024
    if not math.isfinite(max_body_size) or max_body_size < 1:
        raise ConfigError(f"{path}: server.max_body_size_mb должен задавать конечный размер не меньше одного байта")
    max_concurrent = _typed(server, "max_concurrent_requests", 200, int, "server")
    max_pending = _typed(server, "max_pending_deliveries", 10_000, int, "server")
    shutdown_timeout = _typed(server, "shutdown_timeout", 30.0, float, "server")
    if max_concurrent < 1 or max_pending < 1:
        raise ConfigError(f"{path}: server.max_concurrent_requests и max_pending_deliveries должны быть >= 1")
    if shutdown_timeout < 0:
        raise ConfigError(f"{path}: server.shutdown_timeout должен быть >= 0")

    return Settings(
        host=_typed(server, "host", "0.0.0.0", str, "server"),
        port=port,
        max_body_bytes=int(max_body_size),
        max_concurrent_requests=max_concurrent,
        max_pending_deliveries=max_pending,
        shutdown_timeout=shutdown_timeout,
        log_dir=_resolve(base, _typed(logging_, "dir", "../logs", str, "logging")),
        log_level=level,
        log_console=_typed(logging_, "console", True, bool, "logging"),
        webhooks_dir=_resolve(base, _typed(raw, "webhooks_dir", "./webhooks", str, "config")),
        default_timeout=default_timeout,
        default_retry=_parse_retry(defaults.get("retry"), RetryPolicy(), "defaults"),
        system_webhook=_parse_system_webhook(notifications),
    )


def load_hooks(settings: Settings) -> list[Hook]:
    if not settings.webhooks_dir.is_dir():
        raise ConfigError(f"каталог с webhook-ами не найден: {settings.webhooks_dir}")

    files = sorted(
        p for p in settings.webhooks_dir.iterdir()
        if p.suffix in (".yaml", ".yml") and not p.name.startswith(("_", "."))
    )
    hooks: list[Hook] = []
    for f in files:
        hook = _parse_hook(f, settings)
        if hook is not None:
            if len(hook.outputs) > settings.max_pending_deliveries:
                raise ConfigError(f"{f}: число активных outputs превышает server.max_pending_deliveries")
            hooks.append(hook)

    seen: dict[tuple[str, str], Hook] = {}
    names: dict[str, Hook] = {}
    for hook in hooks:
        if hook.name in names:
            raise ConfigError(f"{hook.source} и {names[hook.name].source}: одинаковое имя webhook")
        names[hook.name] = hook
        for method in hook.methods:
            key = (method, hook.path)
            if key in seen:
                raise ConfigError(f"{hook.source} и {seen[key].source}: повторяется {method} {hook.path}")
            seen[key] = hook
    if not hooks:
        raise ConfigError(f"в {settings.webhooks_dir} нет ни одного включённого webhook (*.yaml)")
    return hooks


def load_config(config_path: Path) -> tuple[Settings, list[Hook]]:
    settings = load_settings(config_path)
    return settings, load_hooks(settings)
