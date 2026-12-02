import asyncio
import gzip
import hmac
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from splitter.config import ConfigError, RetryPolicy, load_config
from splitter.forwarder import _parse_retry_after
from splitter.server import create_app


def write_config(directory, settings, hook):
    root = Path(directory)
    (root / "webhooks").mkdir(exist_ok=True)
    (root / "webhooks" / "test.yaml").write_text(yaml.safe_dump(hook), encoding="utf-8")
    config = root / "config.yaml"
    config.write_text(yaml.safe_dump(settings), encoding="utf-8")
    return config


def signature(secret, body):
    return "sha256=" + hmac.digest(secret, body, "sha256").hex()


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.hook = {"path": "/hooks/test", "outputs": [{"url": "http://localhost:9000"}]}

    def test_numeric_and_boolean_environment_values(self):
        config = write_config(
            self.directory,
            {"server": {"port": "${SPLITTER_PORT:-8080}"}, "logging": {"console": "${SPLITTER_CONSOLE}"}},
            self.hook,
        )
        with patch.dict(os.environ, {"SPLITTER_PORT": "", "SPLITTER_CONSOLE": "false"}):
            settings, _ = load_config(config)
        self.assertEqual(settings.port, 8080)
        self.assertFalse(settings.log_console)

    def test_invalid_limits_and_output_url(self):
        for server in (
            {"max_concurrent_requests": 0},
            {"max_pending_deliveries": 0},
            {"max_body_size_mb": float("inf")},
            {"shutdown_timeout": -1},
        ):
            with self.subTest(server=server), self.assertRaises(ConfigError):
                load_config(write_config(self.directory, {"server": server}, self.hook))
        self.hook["outputs"][0]["url"] = "https://user:secret@localhost:wrong/path"
        with self.assertRaises(ConfigError) as error:
            load_config(write_config(self.directory, {}, self.hook))
        self.assertNotIn("secret", str(error.exception))

    def test_retry_after_and_backoff(self):
        with patch("splitter.forwarder.time.time", return_value=0):
            self.assertEqual(_parse_retry_after("Thu, 01 Jan 1970 00:01:00 GMT"), 60)
        self.assertEqual(_parse_retry_after("12"), 12)
        self.assertIsNone(_parse_retry_after("inf"))
        with patch("splitter.config.random.uniform", return_value=0.2):
            self.assertEqual(RetryPolicy(max_delay=2).delay_for(5000), 2)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_signed_gzip_fanout_retry_and_overload(self):
        requests = {"pass": [], "sign": []}
        first_attempt = asyncio.Event()
        release = asyncio.Event()
        retried = asyncio.Event()

        async def receive(request):
            channel = request.match_info["channel"]
            requests[channel].append((await request.read(), request.headers, list(request.query.items())))
            if channel == "sign":
                if len(requests[channel]) == 1:
                    first_attempt.set()
                    await release.wait()
                    return web.Response(status=503, headers={"Retry-After": "0"})
                retried.set()
            return web.Response(status=204)

        sink_app = web.Application()
        sink_app.router.add_post("/{channel}", receive)
        sink = TestServer(sink_app)
        await sink.start_server(auto_decompress=False)
        self.addAsyncCleanup(sink.close)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = write_config(
            temp.name,
            {
                "server": {"max_pending_deliveries": 2, "shutdown_timeout": 1},
                "defaults": {"retry": {"initial_delay": 0, "max_attempts": 2}},
            },
            {
                "path": "/hooks/test",
                "secret": "incoming",
                "signature_header": "X-Original-Signature",
                "outputs": [
                    {"name": "pass", "url": str(sink.make_url("/pass?source=test"))},
                    {
                        "name": "sign",
                        "url": str(sink.make_url("/sign")),
                        "secret": "outgoing",
                        "signature_header": "X-New-Signature",
                        "forward_query": False,
                    },
                ],
            },
        )
        settings, hooks = load_config(config)
        splitter = TestServer(create_app(settings, hooks))
        await splitter.start_server(auto_decompress=False)
        self.addAsyncCleanup(splitter.close)

        body = gzip.compress(b'{"event":"test"}')
        signed = signature(b"incoming", body)
        url = splitter.make_url("/hooks/test?key=one&key=two")
        headers = [
            ("Content-Encoding", "gzip"), ("X-Original-Signature", signed),
            ("X-Label", "one"), ("X-Label", "two"),
            ("Connection", "X-Local"), ("X-Local", "ignored"),
        ]
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as client:
            try:
                async with client.post(url, data=body) as response:
                    self.assertEqual(response.status, 401)
                async with client.post(url, data=body, headers=headers) as response:
                    self.assertEqual(response.status, 202)
                    delivery_id = response.headers["X-Webhook-Splitter-Delivery"]
                    self.assertEqual((await response.json())["delivery_id"], delivery_id)
                await asyncio.wait_for(first_attempt.wait(), 5)
                async with client.post(url, data=body, headers=headers) as response:
                    self.assertEqual(response.status, 503)
                    self.assertEqual(response.headers["Retry-After"], "5")
                async with client.get(splitter.make_url("/healthz")) as response:
                    self.assertGreater((await response.json())["pending_deliveries"], 0)
            finally:
                release.set()
            await asyncio.wait_for(retried.wait(), 5)

        self.assertEqual(len(requests["pass"]), 1)
        self.assertEqual(len(requests["sign"]), 2)
        for received_body, received_headers, _ in requests["pass"] + requests["sign"]:
            self.assertEqual(received_body, body)
            self.assertEqual(received_headers["Content-Encoding"], "gzip")
            self.assertEqual(received_headers.getall("X-Label"), ["one", "two"])
            self.assertNotIn("X-Local", received_headers)
            self.assertEqual(received_headers["X-Webhook-Splitter-Delivery"], delivery_id)
        _, pass_headers, pass_query = requests["pass"][0]
        self.assertEqual(pass_headers["X-Original-Signature"], signed)
        self.assertEqual(pass_query, [("source", "test"), ("key", "one"), ("key", "two")])
        for _, sign_headers, sign_query in requests["sign"]:
            self.assertNotIn("X-Original-Signature", sign_headers)
            self.assertEqual(sign_headers["X-New-Signature"], signature(b"outgoing", body))
            self.assertEqual(sign_query, [])
