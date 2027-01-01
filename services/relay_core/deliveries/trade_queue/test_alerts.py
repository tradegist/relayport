"""Unit tests for who gets the emails of the trade queue."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.test_support import insert_user
from relay_core.console_db.users import UserId, owner_id_of_user
from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue import alerts
from relay_core.deliveries.trade_queue.store import LossSummary, OwnedTradeQueue
from relay_core.relay_id import RelayId

_ADMIN = UserId("a" * 32)
_USER = UserId("b" * 32)
_NOW = 1_800_000_000


class _AlertsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        env_patcher = patch.dict(os.environ, {
            "CONSOLE_DB_PATH": str(Path(tmp.name) / "console.sqlite"),
            "DELIVERIES_DB_PATH": str(Path(tmp.name) / "deliveries.sqlite"),
        })
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        with connect_console_db() as conn:
            insert_user(conn, _ADMIN, sign_in_name="admin", is_admin=True)
            insert_user(conn, _USER, sign_in_name="someone", is_admin=False)
        alert_patcher = patch.object(alerts, "send_alert", return_value="sent")
        self.send_alert = alert_patcher.start()
        self.addCleanup(alert_patcher.stop)


class TestWhoGetsAnEmail(_AlertsTestCase):
    def test_admin_gets_the_emails_about_their_own_notifiers(self) -> None:
        result = alerts.alert_owner(
            owner_id_of_user(_ADMIN), subject="s", body="b", key="k",
        )
        self.assertEqual(result, "sent")
        self.send_alert.assert_called_once_with(subject="s", body="b", key="k")

    def test_another_owners_email_is_logged_and_not_sent_to_the_host(self) -> None:
        with self.assertLogs("deliveries.trade_queue", "WARNING") as logs:
            result = alerts.alert_owner(owner_id_of_user(_USER), subject="s", body="b", key="k")
        self.assertEqual(result, "not_configured")
        self.send_alert.assert_not_called()
        self.assertIn("only the admin has an address", logs.output[0])

    def test_owner_who_is_nobody_gets_nothing(self) -> None:
        with self.assertLogs("deliveries.trade_queue", "WARNING"):
            result = alerts.alert_owner(
                owner_id_of_user(UserId("c" * 32)), subject="s", body="b", key="k",
            )
        self.assertEqual(result, "not_configured")

    def test_console_db_that_cannot_be_read_sends_nothing_and_says_so(self) -> None:
        # A path no user can create a file at: its directory is a file.
        blocker = self.tmp_dir / "not-a-directory"
        blocker.write_text("")
        with patch.dict(os.environ, {"CONSOLE_DB_PATH": str(blocker / "console.sqlite")}), \
             self.assertLogs("deliveries.trade_queue", "ERROR") as logs:
            result = alerts.alert_owner(owner_id_of_user(_ADMIN), subject="s", body="b", key="k")
        self.assertEqual(result, "failed")
        self.assertNotIn("not-a-directory", logs.output[0])
        self.send_alert.assert_not_called()

    def test_host_gets_its_alerts_whoever_owns_the_trades(self) -> None:
        alerts.tell_host_trades_were_not_queued(RelayId("ibkr"), "OperationalError")
        alerts.tell_host_of_server_failure("q1", "Sandbox unreachable")
        alerts.tell_host_queue_is_late(late_owner_count=3, longest_wait_s=1800)
        subjects = [call.kwargs["subject"] for call in self.send_alert.call_args_list]
        self.assertEqual(subjects, [
            "[relayport] (ibkr) trades could not be queued",
            "[relayport] trade queue: writes fail because of a problem on the server "
            "(Sandbox unreachable)",
            "[relayport] trade queue is late: a due trade has waited 30 minutes",
        ])
        keys = [call.kwargs["key"] for call in self.send_alert.call_args_list]
        self.assertEqual(len({*keys}), 3)


class TestEmailThatIsDue(_AlertsTestCase):
    def _send(self, owner: UserId = _ADMIN, *, now: int = _NOW) -> object:
        with connect() as conn:
            return alerts.send_owner_email_if_due(
                OwnedTradeQueue(conn, owner_id_of_user(owner)), owner_id_of_user(owner),
                notifier_id="q1", kind="first_failure", interval_s=3600,
                subject="s", body="b", now=now,
            )

    def test_sent_once_per_interval(self) -> None:
        self.assertEqual(self._send(), "sent")
        self.assertIsNone(self._send(now=_NOW + 3599))
        self.assertEqual(self._send(now=_NOW + 3600), "sent")
        self.assertEqual(self.send_alert.call_count, 2)

    def test_email_that_failed_is_due_again_at_once(self) -> None:
        self.send_alert.return_value = "failed"
        self.assertEqual(self._send(), "failed")
        self.send_alert.return_value = "sent"
        self.assertEqual(self._send(), "sent")

    def test_owner_without_an_address_is_logged_once_per_interval(self) -> None:
        with self.assertLogs("deliveries.trade_queue", "WARNING") as logs:
            self.assertEqual(self._send(_USER), "not_configured")
            self.assertIsNone(self._send(_USER))
        self.assertEqual(len(logs.output), 1)

    def test_one_owners_email_does_not_use_up_anothers(self) -> None:
        with self.assertLogs("deliveries.trade_queue", "WARNING"):
            self._send(_USER)
        self.assertEqual(self._send(_ADMIN), "sent")


class TestWording(unittest.TestCase):
    def test_emails_hold_names_counts_and_ids_only(self) -> None:
        summary = LossSummary(delivery_count=4, lost_trade_count=31, row_ids=(1, 2, 3, 4))
        subject, body = alerts.lost_trades_email("Sheet", "q1", summary)
        self.assertEqual(subject, "[relayport] Sheet: 31 trade(s) not delivered")
        self.assertIn("Trades lost:    31", body)
        self.assertIn("In deliveries:  4", body)
        for holds_all, text in ((True, "None of its trades"), (False, "other trades are still")):
            subject, body = alerts.first_failure_email(
                "Sheet", "q1", holds_all=holds_all, pause_after_days=30,
            )
            self.assertIn(text, body)
            self.assertIn("Notifier id: q1", body)
            self.assertIn(
                "If no trade can be written for 30 days, RelayPort pauses the notifier.\n", body,
            )
        subject, body = alerts.nearly_full_email(4321)
        self.assertIn("4321", subject)
