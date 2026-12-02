"""HTTP-сервер: принимает входящие webhook и мгновенно отвечает, доставка идёт в фоне."""
from __future__ import annotations

import logging
import time
import uuid
from typing import AsyncIterator

from aiohttp import web

from .config import ConfigError, Hook, Settings
from .forwarder import Forwarder, IncomingRequest
from .signing import verify_signature

log = logging.getLogger("splitter.server")

FORWARDER = web.AppKey("forwarder", Forwarder)


def _make_handler(hook: Hook):
    async def handler(request: web.Request) -> web.Response:
        forwarder = request.app[FORWARDER]
        # Сырые байты тела. Подпись считается именно по ним, поэтому JSON не парсим.
        body = await request.read()
        delivery_id = uuid.uuid4().hex[:16]

        if hook.signing is not None:
            signatures = request.headers.getall(hook.signing.header, [])
            if len(signatures) != 1 or not verify_signature(hook.signing, body, signatures[0]):
                log.warning("delivery=%s hook=%s отклонено: неверная или отсутствующая подпись (%s), remote=%s",
                            delivery_id, hook.name, hook.signing.header, request.remote)
                return web.json_response({"error": "invalid signature"}, status=401)

        incoming = IncomingRequest(
            delivery_id=delivery_id,
            hook=hook.name,
            method=request.method,
            query=tuple(request.query.items()),
            headers=tuple(request.headers.items()),
            body=body,
            remote=request.remote,
            received_at=time.monotonic(),
            signature_header=hook.signing.header if hook.signing else None,
        )
        if not forwarder.submit(incoming, hook):
            log.error("delivery=%s hook=%s отклонено: очередь доставок переполнена или сервис останавливается "
                      "(в очереди %d)", delivery_id, hook.name, forwarder.pending)
            return web.json_response(
                {"error": "service overloaded, retry later"}, status=503, headers={"Retry-After": "5"}
            )

        log.info("delivery=%s hook=%s принято: %s %s, %d байт, remote=%s, выходов=%d",
                 delivery_id, hook.name, request.method, hook.path, len(body), request.remote, len(hook.outputs))
        return web.json_response(
            {"status": "accepted", "delivery_id": delivery_id},
            status=hook.response_status,
            headers={"X-Webhook-Splitter-Delivery": delivery_id},
        )

    return handler


async def _healthz(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "pending_deliveries": request.app[FORWARDER].pending})


def create_app(settings: Settings, hooks: list[Hook], *, log_routes: bool = True) -> web.Application:
    app = web.Application(client_max_size=settings.max_body_bytes)

    async def forwarder_ctx(app: web.Application) -> AsyncIterator[None]:
        forwarder = Forwarder(
            max_concurrent_requests=settings.max_concurrent_requests,
            max_pending_deliveries=settings.max_pending_deliveries,
        )
        await forwarder.start()
        app[FORWARDER] = forwarder
        yield
        # Вызывается после остановки приёма запросов: дожидаемся уже принятых доставок.
        await forwarder.close(settings.shutdown_timeout)

    app.cleanup_ctx.append(forwarder_ctx)
    app.router.add_get("/healthz", _healthz)

    for hook in hooks:
        handler = _make_handler(hook)
        for method in hook.methods:
            try:
                app.router.add_route(method, hook.path, handler)
            except (ValueError, RuntimeError) as e:
                raise ConfigError(f"{hook.source}: не удалось зарегистрировать {method} {hook.path}: {e}") from e
        if not log_routes:
            continue
        if not hook.outputs:
            log.warning("webhook '%s' (%s): нет включённых outputs — запросы принимаются и отбрасываются",
                        hook.name, hook.path)
        for out in hook.outputs:
            log.info("webhook '%s': %s %s -> output '%s' (%s), подпись=%s, попыток=%d",
                     hook.name, "/".join(hook.methods), hook.path, out.name, out.target,
                     out.signing.header if out.signing else "нет", out.retry.max_attempts)
    return app
