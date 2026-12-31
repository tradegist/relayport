"""Unit tests for what Google adds to the relay process."""

import os
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web

from integrations.google.connections import GoogleConnections
from integrations.google.integration import build_google_integration

_CLIENT = {
    "GOOGLE_OAUTH_CLIENT_ID": "id", "GOOGLE_OAUTH_CLIENT_SECRET": "secret",
    "CONSOLE_PUBLIC_URL": "https://trade.example.com",
}
_NO_CLIENT = dict.fromkeys(_CLIENT, "")


class TestBuildGoogleIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_endpoints_and_weekly_refresh_share_the_connections(self) -> None:
        """Their locks are in it."""
        with patch.dict(os.environ, _CLIENT), \
             patch("integrations.google.integration.register_google_routes") as register, \
             patch(
                 "integrations.google.integration.run_weekly_refresh", new_callable=AsyncMock,
             ) as refresh:
            integration = build_google_integration()
            integration.register_routes(web.Application())
            (job,) = integration.background_jobs
            await job()
        (connections,) = refresh.await_args_list[0].args
        self.assertIsInstance(connections, GoogleConnections)
        self.assertIs(register.call_args.kwargs["connections"], connections)

    def test_host_is_told_when_the_total_is_reached(self) -> None:
        with patch.dict(os.environ, _CLIENT), \
             patch("integrations.google.integration.TotalReachedEmails") as emails, \
             patch("integrations.google.integration.RequestLimits") as limits:
            build_google_integration()
        self.assertIs(limits.call_args.kwargs["on_total_reached"], emails.return_value.tell_host)

    def test_without_a_client_nothing_runs_in_the_background(self) -> None:
        with patch.dict(os.environ, _NO_CLIENT):
            integration = build_google_integration()
        self.assertEqual(len(integration.background_jobs), 0)
        app = web.Application()
        integration.register_routes(app)
        self.assertTrue(list(app.router.routes()))

    def test_incomplete_settings_are_refused(self) -> None:
        for missing in _CLIENT:
            with self.subTest(missing=missing), \
                 patch.dict(os.environ, {**_CLIENT, missing: ""}), \
                 self.assertRaisesRegex(SystemExit, missing):
                build_google_integration()


if __name__ == "__main__":
    unittest.main()
