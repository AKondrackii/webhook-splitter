"""Asynchronous webhook fan-out with retries."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime

import aiohttp
from multidict import CIMultiDict
from yarl import URL

from .config import Hook, Output
from .signing import compute_signature

log = logging.getLogger("splitter.forwarder")

# Headers that should be omitted when forwarding:
#  * hop-by-hop (RFC 9110/9112) headers apply to a specific TCP connection.
#  * The client sets host and content-length for the new destination and body.
#  * accept-encoding and expect apply to the original sender's connection.
# All other headers (including Cookie, Authorization, User-Agent, Content-Type,
# Content-Encoding, X-* headers and signatures) are forwarded unchanged.
SKIP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade",
    "host", "content-length", "accept-encoding", "expect",
})


@dataclass(frozen=True, slots=True)
class IncomingRequest:
    delivery_id: str
    hook: str
    method: str
    query: tuple[tuple[str, str], ...]
    headers: tuple[tuple[str, str], ...]   # Pairs preserve order and duplicates.
    body: bytes                            # Raw bytes exactly as received.
    remote: str | None
    received_at: float
    signature_header: str | None = None


@dataclass(slots=True)
class _Attempt:
    ok: bool
    retryable: bool = False
    status: int | None = None
    detail: str = ""
    retry_after: float | None = None


def build_url(out: Output, req: IncomingRequest) -> URL:
    url = URL(out.url)
    if out.forward_query and req.query:
        url = url.extend_query(list(req.query))
    return url


def build_headers(req: IncomingRequest, out: Output) -> CIMultiDict[str]:
    headers: CIMultiDict[str] = CIMultiDict()
    original_host = None
    forwarded_for: list[str] = []
    connection_headers = {
        token.strip().lower()
        for name, value in req.headers if name.lower() == "connection"
        for token in value.split(",")
    }
    original_signature = req.signature_header.lower() if out.signing and req.signature_header else None
    for name, value in req.headers:
        lname = name.lower()
        if lname in connection_headers or lname == original_signature:
            continue
        if lname == "host":
            original_host = value
        if lname == "x-forwarded-for":
            forwarded_for.append(value)
        if lname in SKIP_HEADERS or lname == "x-forwarded-for":
            continue
        headers.add(name, value)

    if req.remote:
        forwarded_for.append(req.remote)
    if forwarded_for:
        headers["X-Forwarded-For"] = ", ".join(forwarded_for)
    if original_host and "X-Forwarded-Host" not in headers:
        headers["X-Forwarded-Host"] = original_host
    headers["X-Webhook-Splitter-Delivery"] = req.delivery_id

    for name in out.headers_remove:
        headers.popall(name, None)
    for name, value in out.headers_add.items():
        headers[name] = value

    if out.signing is not None:
        # Recalculate the signature with this output's secret and replace the original.
        headers[out.signing.header] = compute_signature(out.signing, req.body)
    return headers


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            seconds = float(value)
        else:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = date.timestamp() - time.time()
    except (ValueError, OverflowError, OSError):
        return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


class Forwarder:
    def __init__(self, *, max_concurrent_requests: int, max_pending_deliveries: int) -> None:
        self._sem = asyncio.Semaphore(max_concurrent_requests)
        self._max_pending = max_pending_deliveries
        self._tasks: set[asyncio.Task[None]] = set()
        self._session: aiohttp.ClientSession | None = None
        self._closing = False

    @property
    def pending(self) -> int:
        return len(self._tasks)

    async def start(self) -> None:
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=0, ttl_dns_cache=300),
            # Disable the cookie jar to prevent cookies from one output leaking
            # into another. Forward cookies only from the incoming request.
            cookie_jar=aiohttp.DummyCookieJar(),
            # Preserve the absence of Content-Type and User-Agent.
            skip_auto_headers=("Content-Type", "User-Agent"),
        )

    def submit(self, req: IncomingRequest, hook: Hook) -> bool:
        """Queue deliveries. Return False if the service is overloaded or shutting down."""
        if self._closing or len(self._tasks) + len(hook.outputs) > self._max_pending:
            return False
        for out in hook.outputs:
            task = asyncio.create_task(self._deliver(req, out), name=f"{req.delivery_id}:{out.name}")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return True

    async def close(self, timeout: float) -> None:
        self._closing = True
        if self._tasks:
            log.info("Shutting down: waiting for %d deliveries (up to %.0f s)", len(self._tasks), timeout)
            _, pending = await asyncio.wait(set(self._tasks), timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        if self._session is not None:
            await self._session.close()

    # ------------------------------------------------------------------ #
    async def _deliver(self, req: IncomingRequest, out: Output) -> None:
        tag = f"delivery={req.delivery_id} hook={req.hook} output={out.name}"
        policy = out.retry
        try:
            for attempt in range(1, policy.max_attempts + 1):
                res = await self._attempt(req, out)
                age = time.monotonic() - req.received_at
                if res.ok:
                    log.info("%s delivered: status=%s attempt=%d/%d in %.2f s",
                             tag, res.status, attempt, policy.max_attempts, age)
                    return
                if not res.retryable:
                    log.error("%s DELIVERY FAILED (non-retryable): %s", tag, res.detail)
                    return
                if attempt >= policy.max_attempts:
                    log.error("%s DELIVERY FAILED after %d attempts in %.1f s: %s",
                              tag, attempt, age, res.detail)
                    return
                delay = policy.delay_for(attempt)
                if res.retry_after is not None:
                    delay = min(max(delay, res.retry_after), policy.max_delay)
                log.warning("%s attempt %d/%d failed (%s), retrying in %.1f s",
                            tag, attempt, policy.max_attempts, res.detail, delay)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            log.error("%s DELIVERY FAILED: service stopped before retries completed", tag)
            raise
        except Exception as e:
            log.error("%s internal delivery error: %s", tag, type(e).__name__)

    async def _attempt(self, req: IncomingRequest, out: Output) -> _Attempt:
        assert self._session is not None
        method = out.method or req.method
        try:
            url = build_url(out, req)
            headers = build_headers(req, out)
            async with self._sem:
                async with self._session.request(
                    method,
                    url,
                    data=req.body or None,
                    headers=headers,
                    allow_redirects=False,  # A redirect could turn POST into GET and lose the body.
                    timeout=aiohttp.ClientTimeout(total=out.timeout),
                ) as resp:
                    status = resp.status
                    if 200 <= status < 300:
                        return _Attempt(ok=True, status=status)
                    return _Attempt(
                        ok=False,
                        retryable=status in out.retry.retry_statuses,
                        status=status,
                        detail=f"HTTP {status}",
                        retry_after=_parse_retry_after(resp.headers.get("Retry-After")) if status in (429, 503) else None,
                    )
        except asyncio.TimeoutError:
            return _Attempt(ok=False, retryable=True, detail=f"timeout after {out.timeout:g} s")
        except (aiohttp.ClientError, OSError) as e:
            return _Attempt(ok=False, retryable=True, detail=type(e).__name__)
