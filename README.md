# webhook-splitter

Принимает webhook по одному пути и параллельно рассылает его на любое число выходных URL.
Python 3.10+, `aiohttp` + `PyYAML`.

## Запуск

```bash
python -m venv .venv && . .venv/bin/activate
python -m pip install -r splitter/requirements.txt

python -m splitter --check -c config/config.yaml   # проверить конфиги
python -m splitter -c config/config.yaml           # запустить
```

Тесты запускаются командой `python -m unittest discover -s tests -v`.
Интеграционный тест использует временные HTTP-порты на `127.0.0.1`.

Для запуска через systemd подготовьте системного пользователя и группу `webhook-splitter`.
Разместите код с виртуальным окружением в `/opt/webhook-splitter`, а `config.yaml` и каталог
`webhooks/` в `/etc/webhook-splitter`. Укажите `logging.dir: /var/log/webhook-splitter`
в серверной конфигурации и сохраните секреты в `/etc/webhook-splitter/env`.
Порядок установки unit-файла указан в `deploy/webhook-splitter.service`.

## Docker

Образ собирается для `linux/amd64` и `linux/arm64`. Для запуска нужен Docker Compose 2.24
или новее.

1. Подготовьте `config/config.yaml` и добавьте хотя бы один включённый webhook в `config/webhooks/`.
   Compose монтирует файл и каталог в `/app/config/` только для чтения. Они должны быть
   доступны пользователю контейнера с UID `10001`. Другой каталог можно задать переменной
   `WEBHOOK_SPLITTER_CONFIG_DIR`.
2. Укажите в `.env` адрес образа, например
   `WEBHOOK_SPLITTER_IMAGE=your-dockerhub-namespace/webhook-splitter:latest`, и добавьте
   туда переменные, используемые в ваших YAML-файлах.
3. Проверьте конфигурацию и запустите сервис.

   ```bash
   docker compose run --rm webhook-splitter --check
   docker compose up -d
   ```

Compose публикует порт `8080`. Для другого порта на хосте задайте `WEBHOOK_SPLITTER_PORT`;
в контейнере оставьте `server.port: 8080`. При стандартном `logging.dir: ../logs` файлы логов
хранятся в именованном томе `splitter-logs`.

Для локальной сборки выполните `docker build -t webhook-splitter:local .` и укажите
`WEBHOOK_SPLITTER_IMAGE=webhook-splitter:local`.

### Публикация релиза в Docker Hub

1. Создайте репозиторий `webhook-splitter` в Docker Hub и выпустите токен с правом записи.
2. В GitHub откройте **Settings → Secrets and variables → Actions**.
   Во вкладке **Variables** создайте переменную репозитория `DOCKERHUB_USERNAME` с логином Docker Hub.
   Во вкладке **Secrets** создайте секрет репозитория `DOCKERHUB_TOKEN` с токеном.
   Для публикации в namespace организации добавьте переменную `DOCKERHUB_NAMESPACE`.
   Если `DOCKERHUB_USERNAME` уже хранится в секрете репозитория, workflow использует его
   при отсутствии одноимённой переменной.
3. Опубликуйте GitHub Release из коммита с workflow. После проверки конфигурации и тестов
   GitHub Actions опубликует образ с тегом релиза, например `v1.0.0`. Стабильный релиз
   также обновит `latest`. Для предварительного релиза публикуется тег версии.

Если публикация прервалась на авторизации, проверьте обе настройки и перезапустите задачу
в разделе **Actions** через **Re-run failed jobs**.

## Конфигурация (YAML)

* `config/config.yaml` — глобальные настройки (порт, лимиты, логи, retry по умолчанию).
* `config/webhooks/*.yaml` — **один файл = один входящий webhook** со списком `outputs`.
  Файлы, начинающиеся с `_` или `.`, игнорируются; `enabled: false` отключает файл или output.
* В строковых значениях работает `${ENV_VAR}` / `${ENV_VAR:-default}`. Для числовых полей
  подставляйте числа, для логических — `true` или `false`. Секреты храните в окружении.
* Опечатки в именах полей и неопределённые переменные — ошибка при старте, а не молчаливый пропуск.

Минимальный пример маршрута находится в `tests/fixtures/config/webhooks/smoke.yaml`.
Для рабочего запуска укажите свои адреса получателей и секреты.

## Что и как пересылается

| Что | Поведение |
|---|---|
| Тело | байт-в-байт (gzip не распаковывается, JSON не парсится) |
| Заголовки | все, включая `Cookie`, `Authorization`, `Content-Type`, `User-Agent`; кроме hop-by-hop (`Host`, `Content-Length`, `Connection`, `Transfer-Encoding`...) |
| Метод / query | метод как во входящем (или `method:` в output); query дописывается к URL (`forward_query`) |
| Добавляются | `X-Forwarded-For`, `X-Forwarded-Host`, `X-Webhook-Splitter-Delivery` (id доставки для сквозного поиска в логах) |
| Секрет output | если задан `secret` — подпись HMAC пересчитывается этим секретом. Заголовок подписи, указанный для входящего webhook, заменяется заголовком выходной подписи. Без секрета output исходная подпись пересылается вместе с телом |
| Секрет входящего | если задан `secret` на уровне webhook — запросы с неверной подписью получают 401 |

Отправителю сервис отвечает сразу (`202`, настраивается `response_status`), доставка идёт в фоне.
При переполнении очереди сервис отвечает `503` с `Retry-After: 5`. Маршрут `GET /healthz`
показывает число незавершённых доставок.

## Повторы

Экспоненциальный backoff с jitter. Повторяются сетевые ошибки, таймауты и статусы из
`retry_statuses` (по умолчанию 408, 425, 429, 500, 502, 503, 504). Для 429 и 503 учитывается
`Retry-After` в секундах или в формате HTTP-даты, с ограничением `max_delay`.
Остальные 4xx и редиректы — сразу ошибка без повторов. Настраивается глобально и на каждый output.

## Логи

* `webhook-splitter.log` — всё (INFO+), `webhook-splitter.error.log` — только ERROR
  (недоставленные webhook-и, падения).
* Каждая строка доставки содержит `delivery=<id> hook=<имя> output=<имя>`.
* Тела, заголовки и полные URL выходов в логи **не пишутся** (там бывают токены).
* Ротацию делает logrotate: `deploy/logrotate.conf` → `/etc/logrotate.d/webhook-splitter`.
  Сервис пишет через `WatchedFileHandler` и сам переоткрывает файл после ротации —
  `copytruncate` и `postrotate` не нужны.

## Ограничения

* Очередь повторов **в памяти**: при падении процесса недоставленные webhook-и теряются.
  При остановке по SIGTERM сервис ждёт до `shutdown_timeout` секунд. Если нужна гарантированная
  доставка, добавьте персистентную очередь (Redis/файл).
* Подпись с timestamp (как у Stripe) для проверки входящих не поддерживается — только HMAC по телу.
