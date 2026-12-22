# webhook-splitter

English | [Русский](README.ru.md)

Webhook-splitter accepts webhooks from an external system at a single URL and
forwards them to multiple recipients in parallel. For example, a payment event
can be sent to a CRM, an analytics platform and a notification service.

```mermaid
flowchart LR
    A[Event source] -->|POST /hooks/orders| B[webhook-splitter]
    B --> C[CRM]
    B --> D[Analytics]
    B --> E[Notifications]
```

- The service responds with `202 Accepted` as soon as the request is queued.
- The request body is forwarded byte for byte, including JSON and gzip-compressed
  data. Authorization headers, cookies and query parameters are preserved by default.
- Delivery to each recipient runs independently. Temporary failures trigger retries
  for the affected recipient.
- Incoming webhook signatures can be verified using HMAC. Each recipient can
  use a separate signing secret for outgoing requests.

## Running with Docker Compose

The `kondrackii/webhook-splitter:latest` image supports `linux/amd64` and
`linux/arm64`. Docker with Compose 2.24 or newer is required.

The version in logs and system notifications reflects the GitHub Release tag
passed when building the image. For manual builds, specify
`--build-arg BUILD_VERSION=v1.2.3`. The default build version is `dev`.

The repository includes [compose.yaml](compose.yaml), [.env.example](.env.example)
and [config/config.yaml](config/config.yaml).

### 1. Prepare the environment

```bash
cp .env.example .env
mkdir -p config/webhooks
```

The `.env` file holds secrets referenced by the YAML configuration.
The host port and volume mounts are defined in `compose.yaml`. The service is
available at `127.0.0.1:8080`. Keep `server.port: 8080` inside the container.
The `./config` directory is mounted read-only at `/app/config`, with writable
logs at `/app/logs`.

The container runs as UID `10001`. On Linux, prepare the host log directory
and grant that user write access.

```bash
sudo mkdir -p /var/log/webhook-splitter
sudo chown 10001:10001 /var/log/webhook-splitter
```

Configuration files must be readable by the container user.

### 2. Configure recipients

Create `config/webhooks/orders.yaml` with the following content.

```yaml
path: /hooks/orders
methods: [POST]
outputs:
  - name: crm
    url: https://crm.example.com/webhooks/orders
  - name: analytics
    url: https://analytics.example.com/webhooks/orders
```

Replace the example URLs with recipient addresses reachable from the container.
Every POST request to `/hooks/orders` will now be forwarded to the CRM and analytics service.

### 3. Start the service

```bash
docker compose pull
docker compose run --rm webhook-splitter --check
docker compose up -d
```

Check the service status.

```bash
curl http://localhost:8080/health
```

```json
{"status":"ok","pending_deliveries":0}
```

The Docker image checks `/health` every 30 seconds. The healthcheck settings
can also be adjusted in `compose.yaml`. Use `docker compose ps` to view the
container's health status.

### 4. Send a test webhook

```bash
curl -i http://localhost:8080/hooks/orders \
  -H 'Content-Type: application/json' \
  -d '{"event":"order.paid","order_id":123}'
```

The service returns HTTP `202` and a JSON response containing a `delivery_id`.
Use this identifier to find the delivery result for each recipient in the logs.

## Access through Nginx

If Nginx runs on the same host, use the [example configuration](deploy/nginx.conf).
Replace `webhook.example.com` with your own domain. The proxy forwards requests
to `127.0.0.1:8080`, preserving the URL path and query parameters.

```bash
sudo cp deploy/nginx.conf /etc/nginx/conf.d/webhook-splitter.conf
sudo nginx -t && sudo systemctl reload nginx
```

Configure HTTPS for the public domain. Set Nginx's `client_max_body_size`
to match `server.max_body_size_mb` in `config/config.yaml`.

## Configuration

Global settings are stored in `config/config.yaml`. Each
`config/webhooks/*.yaml` or `*.yml` file defines a separate incoming webhook.
Files beginning with `_` or `.` are ignored. At least one enabled webhook
is required to start the service.

### Incoming webhook

| Setting | Description |
|---|---|
| `path` | Incoming request path, e.g. `/hooks/orders` |
| `methods` | Allowed HTTP methods (`POST` by default) |
| `enabled` | `false` disables the webhook |
| `response_status` | HTTP status for accepted requests, defaults to `202` |
| `outputs` | List of recipients |

Supported HTTP methods are `GET`, `POST`, `PUT`, `PATCH` and `DELETE`.
The `/health` path is reserved for health checks.

### Recipients (`outputs`)

| Setting | Description |
|---|---|
| `url` | Required HTTP(S) recipient URL |
| `name` | Recipient name used in logs |
| `enabled` | `false` disables the recipient |
| `method` | Overrides the incoming request's HTTP method |
| `timeout` | Timeout for one delivery attempt, in seconds |
| `retry` | Recipient-specific retry settings |
| `headers` | Adds or overrides headers |
| `remove_headers` | Removes the listed headers |
| `forward_query` | `false` disables forwarding incoming URL query parameters |

### Signatures and secrets

YAML values can reference environment variables using `${ENV_VAR}` or
`${ENV_VAR:-default}`. Store secrets in `.env` so Compose passes them
to the container.

To verify incoming signatures and sign requests for a particular recipient,
add separate secrets to `.env`.

```dotenv
INCOMING_WEBHOOK_SECRET=your-source-secret
CRM_WEBHOOK_SECRET=your-crm-secret
```

Configure signatures in `config/webhooks/orders.yaml`.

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

The service verifies the incoming signature and returns `401` if verification fails.
It recalculates the signature for the CRM and preserves the original signature
for analytics.

| Setting | Default |
|---|---|
| `secret` | Signing or verification is disabled if no secret is set |
| `signature_header` | Required for incoming verification when using a secret, defaults to `X-Webhook-Signature` for outputs |
| `signature_algorithm` | `sha256` (also `sha1`, `sha384`, `sha512`) |
| `signature_encoding` | `hex` (also `base64`) |
| `signature_prefix` | Algorithm name followed by `=`, e.g. `sha256=` |

### Limits and retries

Global limits and default retry settings are defined in `config/config.yaml`.

| Setting | Default |
|---|---|
| `server.max_body_size_mb` | 10 MB |
| `server.max_concurrent_requests` | 200 concurrent outgoing HTTP requests |
| `server.max_pending_deliveries` | 10,000 pending deliveries |
| `server.shutdown_timeout` | 30 seconds to wait for deliveries at shutdown |
| `defaults.timeout` | 10 seconds per attempt |
| `defaults.retry.max_attempts` | 5 attempts, including the first |

Network errors, timeouts and HTTP status codes `408`, `425`, `429`, `500`,
`502`, `503` and `504` trigger retries with exponential backoff and jitter.
The service honors the `Retry-After` header for `429` and `503`.
Other non-2xx responses fail without retries by default.
Each recipient can override the `defaults.retry` settings.

When the delivery queue is full, the service returns `503` with
`Retry-After: 5`.

## Logs and management

### System webhook

A single system webhook receives notifications about startup and all errors.
It is disabled by default. To enable it, set the following values in the
`webhook-splitter` service's `environment` in `compose.yaml`.

```yaml
environment:
  SYSTEM_WEBHOOK_ENABLED: "true"
  SYSTEM_WEBHOOK_URL: "https://example.com/system"
  SYSTEM_WEBHOOK_TIMEOUT: "5"
```

Set the token in `.env`, which Compose passes through `env_file`.

```dotenv
SYSTEM_WEBHOOK_TOKEN=your-token
```

You can also pass it directly in `environment`. When `SYSTEM_WEBHOOK_TOKEN`
is set, the service sends an `Authorization: Bearer <token>` header with
each notification. Leave the token empty for recipients without authentication.
Apply changes with `docker compose up -d --force-recreate`.

When running without Docker, use the same environment variables or the
`notifications.system` settings in `config/config.yaml`. Notifications
are posted as JSON to the system webhook URL.

- `event: startup` is sent after the HTTP server starts successfully. Additional
  fields include `host`, `port` and `hooks_count`.
- `event: error` covers all ERROR/CRITICAL log records, including failed
  deliveries, queue overflow, logging setup failures and service crashes.
  Additional fields include `level` and `logger`.

Both events contain `service`, `version`, `hostname`, `timestamp` (UTC)
and `message`. The `X-Webhook-Source: webhook-splitter` header enables
routing of system events in webhook-bot. Temporary delivery failures (WARNING)
are omitted from system notifications. A final delivery failure triggers an
error notification. If the global config.yaml cannot be loaded, the error is
written to stderr because the webhook address is unavailable. YAML error
details are kept in the local output.

Notifications are sent in the background with one attempt per event and a
separate queue with a capacity of 1,000 events. Failed notification deliveries
are logged at WARNING. During shutdown, the service waits for notifications
for up to 5 seconds. The `--check` option validates configuration without
sending notifications.

### Logs

```bash
docker compose ps
docker compose logs -f webhook-splitter
```

By default, log files are stored on the host in `/var/log/webhook-splitter`.

- `webhook-splitter.log` records incoming requests and delivery events, including errors.
- `webhook-splitter.error.log` records errors and failed deliveries.

Logs include the delivery ID (`delivery`), webhook name (`hook`) and recipient
name (`output`). Request bodies, headers and full recipient URLs are omitted.
To rotate log files, use logrotate and adapt the
[example configuration](deploy/logrotate.conf) for the user and group with
UID/GID `10001`.

YAML and `.env` changes take effect after the container is recreated.

```bash
docker compose run --rm webhook-splitter --check
docker compose up -d --force-recreate
```

To update the image, run the following commands.

```bash
docker compose pull
docker compose up -d
```

To stop the service, run the following command.

```bash
docker compose down
```

## Delivery behavior

- HTTP `202` confirms that the webhook has been queued. The logs record the
  actual delivery result for each recipient.
- The queue is stored in memory. Pending deliveries are lost if the service
  crashes. During graceful shutdown, the service waits for them up to
  `server.shutdown_timeout`.
- Recipients may process the same event multiple times due to retries.
- Connection-specific HTTP headers are omitted. The service generates the
  `Host` and `Content-Length` headers for the recipient and adds
  `X-Forwarded-For`, `X-Forwarded-Host` and `X-Webhook-Splitter-Delivery`.
- Incoming HMAC signatures are verified against the raw request body.
  Signatures that include a timestamp in the calculation (e.g. Stripe)
  are unsupported.
