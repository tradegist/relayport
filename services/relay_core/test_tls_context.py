"""One TLS context is built, however many sends are made."""

import ssl
import unittest
from unittest.mock import patch

import httpx
from pydantic import BaseModel

from relay_core.notifier.webhook.notifier import _TIMEOUT, WebhookConfig, WebhookNotifier
from relay_core.tls_context import get_tls_context


class _Payload(BaseModel):
    symbol: str


class TestTlsContext(unittest.TestCase):
    def setUp(self) -> None:
        get_tls_context.cache_clear()
        self.addCleanup(get_tls_context.cache_clear)

    def test_checks_certificates_and_host_names(self) -> None:
        context = get_tls_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_webhook_sends_build_one_and_keep_their_timeouts(self) -> None:
        """With the real client of each send: only the request itself is replaced."""
        requests: list[httpx.Request] = []
        transports: list[httpx.HTTPTransport] = []

        def answer(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
            transports.append(transport)
            requests.append(request)
            return httpx.Response(200)

        notifiers = [
            WebhookNotifier(
                WebhookConfig(url=f"https://{host}.example.com/hook", secret="test-secret"),
                instance_label=host,
            )
            for host in ("one", "two")
        ]
        with patch("ssl.create_default_context", wraps=ssl.create_default_context) as build, \
             patch.object(httpx.HTTPTransport, "handle_request", answer):
            for notifier in (*notifiers, *notifiers):
                notifier.send(_Payload(symbol="AAPL"))
        self.assertEqual(build.call_count, 1)
        # A client of its own for each send, so no connection is kept.
        self.assertEqual(len({id(transport) for transport in transports}), 4)
        for request in requests:
            self.assertEqual(request.extensions["timeout"], _TIMEOUT.as_dict())
