"""Unit tests for the weekly refresh of the connections nobody used."""

import asyncio
import unittest.mock

import httpx

from integrations.google.test_connections import GoogleConnectionsTestCase
from integrations.google.weekly_refresh import (
    QUIET_AFTER_S,
    refresh_quiet_connections,
    run_weekly_refresh,
)
from relay_core.console_db.test_support import ADMIN_OWNER_ID, USER_OWNER_ID


class TestRefreshQuietConnections(GoogleConnectionsTestCase):
    def _run(self) -> int:
        return refresh_quiet_connections(self.connections, clock=lambda: self.now)

    def _connect_quiet_accounts(self, count: int) -> None:
        for number in range(count):
            owner_id = ADMIN_OWNER_ID if number % 2 else USER_OWNER_ID
            self.connect_account(owner_id, self.add_google_account(f"{number}@example.com"))
        self.now += QUIET_AFTER_S + 1

    def test_only_after_a_week_and_once(self) -> None:
        self.connect_account()
        self.now += QUIET_AFTER_S
        self.assertEqual(self._run(), 0)
        self.now += 1
        self.assertEqual(self._run(), 1)
        self.assertEqual(self.stored()[0].refreshed_at, self.now)
        self.assertEqual(self._run(), 0)
        self.assertEqual(self.google.calls["refresh"], 1)

    def test_ended_grant_is_found_and_the_others_go_on(self) -> None:
        self._connect_quiet_accounts(3)
        self.google.end_access(self.google.accounts["0@example.com"])
        self.assertEqual(self._run(), 2)
        self.assertIsNotNone(self.stored(USER_OWNER_ID)[0].ended_at)
        self.assertEqual(self._run(), 0)

    def test_stops_when_google_is_down(self) -> None:
        self._connect_quiet_accounts(6)
        self.google.answer("refresh", httpx.ReadTimeout("slow"))
        self.assertEqual(self._run(), 0)
        self.assertEqual(self.google.calls["refresh"], 3)
        self.assertTrue(all(row.ended_at is None for row in self.stored()))

    def test_stops_when_the_client_is_refused(self) -> None:
        self._connect_quiet_accounts(3)
        self.google.answer("refresh", httpx.Response(401, json={"error": "invalid_client"}))
        self._run()
        self.assertEqual(self.google.calls["refresh"], 1)
        self.send_alert.assert_called_once()

    def test_one_unexpected_error_does_not_stop_the_others(self) -> None:
        self._connect_quiet_accounts(2)
        real = self.connections.refresh_if_quiet
        with unittest.mock.patch.object(
            self.connections, "refresh_if_quiet", side_effect=[RuntimeError("boom"), True],
        ), self.assertLogs("google.weekly_refresh", "ERROR"):
            self.assertEqual(self._run(), 1)
        self.assertEqual(self.connections.refresh_if_quiet, real)

    def test_connection_used_meanwhile_is_left_alone(self) -> None:
        connection_id = self.connect_account()
        self.assertFalse(self.connections.refresh_if_quiet(
            ADMIN_OWNER_ID, connection_id, refreshed_before=int(self.now),
        ))
        self.assertEqual(self.google.calls["refresh"], 0)

    def test_worker_goes_on_after_a_failure(self) -> None:
        with unittest.mock.patch(
            "integrations.google.weekly_refresh.refresh_quiet_connections",
            side_effect=[RuntimeError("boom"), 0],
        ) as refresh, unittest.mock.patch(
            "integrations.google.weekly_refresh.asyncio.sleep",
            side_effect=[None, asyncio.CancelledError()],
        ), self.assertLogs("google.weekly_refresh", "ERROR"), \
             self.assertRaises(asyncio.CancelledError):
            asyncio.run(run_weekly_refresh(self.connections))
        self.assertEqual(refresh.call_count, 2)
