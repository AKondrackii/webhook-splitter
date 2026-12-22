# webhook-splitter

[English](README.md) | Русский

Webhook-splitter принимает webhook от внешней системы по одному URL и параллельно
пересылает его нескольким получателям. Например, событие об оплате можно отправить
одновременно в CRM, аналитику и сервис уведомлений.

```mermaid
flowchart LR
    A[Источник событий] -->|POST /hooks/orders| B[webhook-splitter]
    B --> C[CRM]
    B --> D[Аналитика]
    B --> E[Уведомления]
```

- Сервис сразу отвечает отправителю `202 Accepted` после приёма в очередь.
- Тело запроса передаётся байт-в-байт, включая JSON и сжатые gzip-данные. Заголовки
  авторизации, cookies и параметры запроса сохраняются по умолчанию.
- Доставка каждому получателю выполняется независимо. При временной ошибке сервис
  повторяет запрос только к этому получателю.
- Для входящих запросов можно включить проверку HMAC-подписи, а для каждого
  получателя — сформировать подпись с его собственным секретом.

## Запуск через Docker Compose

Образ `kondrackii/webhook-splitter:latest` собирается для `linux/amd64` и
`linux/arm64`. Требуется Docker с Compose 2.24 или новее.

Версия в логах и системных уведомлениях соответствует тегу GitHub Release,
переданному при сборке образа. Для ручной сборки задайте
`--build-arg BUILD_VERSION=v1.2.3`. Без этого аргумента версия будет `dev`.

В каталоге проекта уже есть [compose.yaml](compose.yaml), [.env.example](.env.example)
и [config/config.yaml](config/config.yaml).

### 1. Подготовьте окружение

```bash
cp .env.example .env
mkdir -p config/webhooks
```

Файл `.env` предназначен для секретов из YAML-конфигурации. Порт на хосте и пути
монтирования заданы в `compose.yaml`. Сервис доступен по `127.0.0.1:8080`.
В контейнере оставьте `server.port: 8080`. Каталог `./config` монтируется в
`/app/config` только для чтения, логи — в `/app/logs` с правом записи.

Контейнер работает от пользователя с UID `10001`. На Linux подготовьте каталог
логов на хосте и предоставьте этому пользователю право записи.

```bash
sudo mkdir -p /var/log/webhook-splitter
sudo chown 10001:10001 /var/log/webhook-splitter
```

Файлы конфигурации должны быть доступны пользователю контейнера для чтения.

### 2. Настройте получателей

Создайте файл `config/webhooks/orders.yaml` со следующим содержимым.

```yaml
path: /hooks/orders
methods: [POST]
outputs:
  - name: crm
    url: https://crm.example.com/webhooks/orders
  - name: analytics
    url: https://analytics.example.com/webhooks/orders
```

Замените адреса на реальные URL получателей, доступные из контейнера. Теперь каждый
POST-запрос на `/hooks/orders` будет отправлен в CRM и аналитику.

### 3. Запустите сервис

```bash
docker compose pull
docker compose run --rm webhook-splitter --check
docker compose up -d
```

Проверьте состояние сервиса.

```bash
curl http://localhost:8080/health
```

```json
{"status":"ok","pending_deliveries":0}
```

Docker-образ проверяет `/health` каждые 30 секунд. Настройки healthcheck можно
изменить в `compose.yaml`. Состояние контейнера показывает `docker compose ps`.

### 4. Отправьте тестовый webhook

```bash
curl -i http://localhost:8080/hooks/orders \
  -H 'Content-Type: application/json' \
  -d '{"event":"order.paid","order_id":123}'
```

В ответ придёт статус HTTP `202` и JSON с идентификатором `delivery_id`.
По этому идентификатору можно найти результат доставки каждому получателю в логах.

## Доступ через Nginx

Если Nginx работает на том же хосте, используйте [пример конфигурации](deploy/nginx.conf).
Замените `webhook.example.com` на свой домен. Прокси передаёт запросы на
`127.0.0.1:8080` с сохранением пути и параметров URL.

```bash
sudo cp deploy/nginx.conf /etc/nginx/conf.d/webhook-splitter.conf
sudo nginx -t && sudo systemctl reload nginx
```

Публичный домен настройте с HTTPS. Значение `client_max_body_size` в Nginx
согласуйте с `server.max_body_size_mb` в `config/config.yaml`.

## Конфигурация

Глобальные настройки находятся в `config/config.yaml`. Каждый файл
`config/webhooks/*.yaml` или `*.yml` описывает отдельный входящий webhook.
Имена файлов, начинающиеся с `_` или `.`, игнорируются. При старте необходим хотя бы
один включённый webhook.

### Входящий webhook

| Параметр | Назначение |
|---|---|
| `path` | Путь приёма, например `/hooks/orders` |
| `methods` | Допустимые HTTP-методы (`POST` по умолчанию) |
| `enabled` | `false` отключает webhook |
| `response_status` | HTTP-статус успешного приёма, по умолчанию `202` |
| `outputs` | Список получателей |

Поддерживаются методы `GET`, `POST`, `PUT`, `PATCH`, `DELETE`. Путь `/health`
зарезервирован для проверки состояния сервиса.

### Получатели (`outputs`)

| Параметр | Назначение |
|---|---|
| `url` | Обязательный HTTP(S)-адрес получателя |
| `name` | Имя получателя для логов |
| `enabled` | `false` отключает получателя |
| `method` | Переопределяет HTTP-метод входящего запроса |
| `timeout` | Таймаут одной попытки доставки в секундах |
| `retry` | Индивидуальные настройки повторов |
| `headers` | Добавляет или переопределяет заголовки |
| `remove_headers` | Удаляет перечисленные заголовки |
| `forward_query` | `false` отключает передачу параметров входящего URL |

### Подписи и секреты

В YAML-файлах поддерживаются ссылки на переменные окружения `${ENV_VAR}` и
`${ENV_VAR:-default}`. Храните секреты в `.env` (Compose передаёт их контейнеру).

Для входящей проверки подписи и отдельного секрета получателя добавьте переменные в `.env`.

```dotenv
INCOMING_WEBHOOK_SECRET=your-source-secret
CRM_WEBHOOK_SECRET=your-crm-secret
```

Настройте подписи в `config/webhooks/orders.yaml`.

```yaml
path: /hooks/orders
secret: ${INCOMING_WEBHOOK_SECRET}
signature_header: X-Hub-Signature-256
outputs:
  - name: crm
    url: https://crm.example.com/webhooks/orders
    secret: ${CRM_WEBHOOK_SECRET}
    signature_header: X-Webhook-Signature
  - name: analytics
    url: https://analytics.example.com/webhooks/orders
```

Сервис проверит входящую подпись и при ошибке вернёт `401`. Для CRM подпись будет
пересчитана, для аналитики исходная подпись сохранится.

| Параметр | Значение по умолчанию |
|---|---|
| `secret` | Подпись отключена, если секрет отсутствует |
| `signature_header` | Обязателен на входе при наличии секрета, на выходе — `X-Webhook-Signature` |
| `signature_algorithm` | `sha256` (также `sha1`, `sha384`, `sha512`) |
| `signature_encoding` | `hex` (также `base64`) |
| `signature_prefix` | Название алгоритма и `=`, например `sha256=` |

### Лимиты и повторы

Основные параметры задаются в `config/config.yaml`.

| Параметр | По умолчанию |
|---|---|
| `server.max_body_size_mb` | 10 МБ |
| `server.max_concurrent_requests` | 200 параллельных исходящих HTTP-запросов |
| `server.max_pending_deliveries` | 10000 незавершённых доставок |
| `server.shutdown_timeout` | 30 секунд ожидания доставок при остановке |
| `defaults.timeout` | 10 секунд на попытку |
| `defaults.retry.max_attempts` | 5 попыток, включая первую |

При сетевых ошибках, таймаутах и HTTP-статусах `408`, `425`, `429`, `500`, `502`,
`503`, `504` доставка повторяется с экспоненциальным увеличением интервала и
случайным разбросом. Для `429` и `503` учитывается заголовок `Retry-After`.
Остальные статусы вне диапазона 2xx завершают доставку без повторов по умолчанию.
Настройки `defaults.retry` можно переопределять для каждого получателя.

При переполнении очереди сервис возвращает `503` с заголовком `Retry-After: 5`.

## Просмотр логов и управление

### Системный webhook

Один системный webhook получает уведомления о запуске и всех ошибках.
По умолчанию он отключён. Для включения укажите адрес в `environment` сервиса
`webhook-splitter` в `compose.yaml`.

```yaml
environment:
  SYSTEM_WEBHOOK_ENABLED: "true"
  SYSTEM_WEBHOOK_URL: "https://example.com/system"
  SYSTEM_WEBHOOK_TIMEOUT: "5"
```

Токен задайте в `.env`, который Compose передаёт через `env_file`.

```dotenv
SYSTEM_WEBHOOK_TOKEN=your-token
```

Также его можно передать непосредственно в `environment`. Если указан
`SYSTEM_WEBHOOK_TOKEN`, сервис отправляет заголовок `Authorization: Bearer <token>`
с каждым уведомлением. Для адресов без авторизации оставьте токен пустым.
После изменения выполните `docker compose up -d --force-recreate`.
Для запуска без Docker можно задать те же переменные окружения или параметры
`notifications.system` в `config/config.yaml`. Уведомления отправляются
на общий URL методом `POST` с JSON:

- `event: startup` — после успешного запуска HTTP-сервера. Дополнительно
  передаются `host`, `port` и `hooks_count`.
- `event: error` — общий webhook для всех записей ERROR/CRITICAL, включая
  окончательно недоставленные запросы, переполнение очереди, ошибки настройки
  логов и аварийную остановку. Дополнительно передаются `level` и `logger`.

Оба события содержат `service`, `version`, `hostname`, `timestamp` (UTC)
и `message`. Заголовок `X-Webhook-Source: webhook-splitter` позволяет
маршрутизировать системные события в webhook-bot. Временные сбои доставки (WARNING) не отправляются, пока доставка
не завершится окончательной ошибкой. Если глобальный config.yaml невозможно
загрузить, адрес webhook ещё неизвестен, поэтому ошибка выводится в stderr.
Подробности ошибок YAML остаются в локальном выводе.

Уведомления отправляются в фоне, одной попыткой, с отдельной очередью на 1000
событий. Сбой отправки уведомления записывается как WARNING. При остановке
сервис ждёт отправки уведомлений до 5 секунд. Команда `--check` проверяет
настройки без отправки уведомлений.

### Логи

```bash
docker compose ps
docker compose logs -f webhook-splitter
```

При стандартных настройках файлы логов сохраняются на хосте в `/var/log/webhook-splitter`.

- `webhook-splitter.log` — события приёма и доставки, включая ошибки.
- `webhook-splitter.error.log` — ошибки и окончательно недоставленные webhook-и.

Логи содержат идентификатор доставки (`delivery`), имя webhook-а (`hook`) и имя
получателя (`output`). Тела запросов, заголовки и полные URL получателей не
записываются. Для ротации файлов используйте logrotate, адаптировав
[пример конфигурации](deploy/logrotate.conf) под пользователя и группу с UID/GID `10001`.

Изменения YAML и `.env` применяются после пересоздания контейнера.

```bash
docker compose run --rm webhook-splitter --check
docker compose up -d --force-recreate
```

Для обновления образа выполните следующие команды.

```bash
docker compose pull
docker compose up -d
```

Для остановки сервиса выполните следующую команду.

```bash
docker compose down
```

## Особенности доставки

- HTTP `202` подтверждает приём webhook-а в очередь. Фактический результат
  доставки каждому получателю фиксируется в логах.
- Очередь хранится в памяти. При аварийной остановке незавершённые доставки теряются.
  При штатной остановке сервис ждёт их завершения до `server.shutdown_timeout`.
- Повторы могут привести к повторной обработке одного события получателем.
- HTTP-заголовки, относящиеся к соединению, исключаются. Заголовки `Host` и
  `Content-Length` формируются для получателя. Сервис добавляет
  `X-Forwarded-For`, `X-Forwarded-Host` и `X-Webhook-Splitter-Delivery`.
- Проверка входящих HMAC-подписей выполняется по сырому телу запроса. Подписи,
  использующие timestamp в вычислении (например, Stripe), не поддерживаются.
