"""Unit tests for the weekly refresh of the connections nobody used."""

import asyncio
import unittest.mock

import httpx

from integrations.google.errors import GoogleUnavailableError
from integrations.google.test_connections import GoogleConnectionsTestCase
from integrations.google.weekly_refresh import (
    QUIET_AFTER_S,
    RefreshLook,
    refresh_quiet_connections,
    run_weekly_refresh,
)
from relay_core.console_db.test_support import ADMIN_OWNER_ID, USER_OWNER_ID
from relay_core.owner_id import OwnerId


class TestRefreshQuietConnections(GoogleConnectionsTestCase):
    def _look(
        self, failed_before: tuple[tuple[OwnerId, str], ...] = (),
    ) -> RefreshLook:
        return refresh_quiet_connections(
            self.connections, clock=lambda: self.now, failed_before=failed_before,
        )

    def _run(self) -> int:
        return self._look().refreshed_count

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

    def test_owner_is_told_of_an_ended_access_at_this_look_or_the_next(self) -> None:
        self.connect_account()
        self.now += QUIET_AFTER_S + 1
        self.google.end_access(self.account)
        self.send_alert.return_value = "failed"
        self._run()
        self.send_alert.return_value = "sent"
        for expected_count in (2, 2):
            self._run()
            self.assertEqual(self.send_alert.call_count, expected_count)

    def test_stops_when_google_is_down(self) -> None:
        self._connect_quiet_accounts(6)
        self.google.answer("refresh", httpx.ReadTimeout("slow"))
        self.assertEqual(self._run(), 0)
        self.assertEqual(self.google.calls["refresh"], 3)
        self.assertTrue(all(row.ended_at is None for row in self.stored()))

    def test_google_still_down_at_the_next_look_gets_no_more_requests(self) -> None:
        self._connect_quiet_accounts(6)
        self.google.answer("refresh", httpx.ReadTimeout("slow"))
        first = self._look()
        second = self._look(first.failed)
        self.assertEqual(self.google.calls["refresh"], 6)
        # The second look asked for three other connections.
        self.assertEqual((len(first.failed), len(second.failed)), (3, 6))

    def test_connections_that_keep_failing_do_not_stop_the_others(self) -> None:
        failing = {
            self.connect_account(
                USER_OWNER_ID, self.add_google_account(f"failing-{number}@example.com"),
            )
            for number in range(3)
        }
        # The others are less quiet: the failing ones come first.
        self.now += 1
        for number in range(2):
            self.connect_account(
                ADMIN_OWNER_ID, self.add_google_account(f"{number}@example.com"),
            )
        self.now += QUIET_AFTER_S + 1
        real = self.connections.refresh_if_quiet

        def refresh_if_quiet(
            owner_id: OwnerId, connection_id: str, *, refreshed_before: int,
        ) -> bool:
            if connection_id in failing:
                raise GoogleUnavailableError("HTTP 400 from the token endpoint")
            return real(owner_id, connection_id, refreshed_before=refreshed_before)

        with unittest.mock.patch.object(
            self.connections, "refresh_if_quiet", side_effect=refresh_if_quiet,
        ):
            first = self._look()
            self.assertEqual(first.refreshed_count, 0)
            self.assertEqual({connection_id for _, connection_id in first.failed}, failing)
            second = self._look(first.failed)
            self.assertEqual(second.refreshed_count, 2)
            self.assertEqual(second.failed, first.failed)
            self.assertEqual(self._look(second.failed).refreshed_count, 0)

    def test_connections_that_keep_failing_do_not_stop_those_that_failed_once(self) -> None:
        failing = {
            self.connect_account(
                USER_OWNER_ID, self.add_google_account(f"failing-{number}@example.com"),
            )
            for number in range(3)
        }
        # The others are less quiet: the failing ones come first.
        self.now += 1
        for number in range(3):
            self.connect_account(
                ADMIN_OWNER_ID, self.add_google_account(f"{number}@example.com"),
            )
        self.now += QUIET_AFTER_S + 1
        real = self.connections.refresh_if_quiet
        google_is_down = True

        def refresh_if_quiet(
            owner_id: OwnerId, connection_id: str, *, refreshed_before: int,
        ) -> bool:
            if google_is_down or connection_id in failing:
                raise GoogleUnavailableError("HTTP 400 from the token endpoint")
            return real(owner_id, connection_id, refreshed_before=refreshed_before)

        with unittest.mock.patch.object(
            self.connections, "refresh_if_quiet", side_effect=refresh_if_quiet,
        ):
            # Two looks with Google down: all six have failed.
            failed = self._look(self._look().failed).failed
            self.assertEqual(len(failed), 6)
            google_is_down = False
            # The failing ones were tried longest ago: they come first once more.
            third = self._look(failed)
            self.assertEqual(third.refreshed_count, 0)
            fourth = self._look(third.failed)
            self.assertEqual(fourth.refreshed_count, 3)
            self.assertEqual({connection_id for _, connection_id in fourth.failed}, failing)

    def test_connection_that_works_again_is_no_longer_failed(self) -> None:
        self._connect_quiet_accounts(2)
        self.google.answer("refresh", httpx.Response(503))
        failed = self._look().failed
        self.assertEqual(len(failed), 2)
        del self.google.before["refresh"]
        look = self._look(failed)
        self.assertEqual((look.refreshed_count, look.failed), (2, ()))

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
        failed = ((ADMIN_OWNER_ID, "connection-1"),)
        with unittest.mock.patch(
            "integrations.google.weekly_refresh.refresh_quiet_connections",
            side_effect=[
                RefreshLook(0, failed), RuntimeError("boom"), RefreshLook(0, ()),
            ],
        ) as refresh, unittest.mock.patch(
            "integrations.google.weekly_refresh.asyncio.sleep",
            side_effect=[None, None, asyncio.CancelledError()],
        ), self.assertLogs("google.weekly_refresh", "ERROR"), \
             self.assertRaises(asyncio.CancelledError):
            asyncio.run(run_weekly_refresh(self.connections))
        # A look that failed leaves what the look before found.
        self.assertEqual(
            [call.kwargs["failed_before"] for call in refresh.call_args_list],
            [(), failed, failed],
        )
