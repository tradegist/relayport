"""One TLS context is built, however many sends are made."""

import socket
import ssl
import unittest
from unittest.mock import patch

import aiohttp
from pydantic import BaseModel

from relay_core.notifier.base import NotifierSendError
from relay_core.notifier.webhook.notifier import WebhookConfig, WebhookNotifier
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

    def test_webhook_sends_build_one_and_each_opens_a_connection_of_its_own(self) -> None:
        """With the real client of each send, to a port where nothing listens."""
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
        notifiers = [
            WebhookNotifier(
                WebhookConfig(url=f"https://127.0.0.1:{port}/{name}", secret="test-secret"),
                instance_label=name,
            )
            for name in ("one", "two")
        ]
        contexts: list[object] = []
        closes_after_each_send: list[object] = []
        build_connector = aiohttp.TCPConnector.__init__

        def record_connector(
            connector: aiohttp.TCPConnector, *, ssl: ssl.SSLContext, force_close: bool,
            use_dns_cache: bool,
        ) -> None:
            contexts.append(ssl)
            closes_after_each_send.append(force_close)
            build_connector(
                connector, ssl=ssl, force_close=force_close, use_dns_cache=use_dns_cache,
            )

        with patch("ssl.create_default_context", wraps=ssl.create_default_context) as build, \
             patch.object(aiohttp.TCPConnector, "__init__", record_connector):
            for notifier in (*notifiers, *notifiers):
                with self.assertRaises(NotifierSendError):
                    notifier.send(_Payload(symbol="AAPL"))
        self.assertEqual(build.call_count, 1)
        self.assertEqual(contexts, [get_tls_context()] * 4)
        # Closed after the send, so no connection is kept.
        self.assertEqual(closes_after_each_send, [True] * 4)
