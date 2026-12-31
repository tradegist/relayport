"""Unit tests for the emails that tell the host about too many requests to Google."""

import unittest
from unittest.mock import MagicMock, patch

from integrations.google.request_limit_alerts import (
    TotalReachedEmails,
    tell_host_google_refused_requests,
)
from integrations.google.request_limits import MAX_OTHER_READS, MAX_WRITES

_DAY_S = 24 * 3600


class _AlertsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.send_alert = MagicMock(return_value="sent")
        patcher = patch("relay_core.deliveries.trade_queue.alerts.send_alert", self.send_alert)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = 1000.0
        self.emails = TotalReachedEmails(clock=lambda: self.now)


class TestTotalReached(_AlertsTestCase):
    def test_once_a_day(self) -> None:
        for _ in range(5):
            self.emails.tell_host("writes")
        self.now += _DAY_S - 1
        self.emails.tell_host("writes")
        self.assertEqual(self.send_alert.call_count, 1)
        self.now += 1
        self.emails.tell_host("writes")
        self.assertEqual(self.send_alert.call_count, 2)

    def test_each_total_has_its_own(self) -> None:
        self.emails.tell_host("writes")
        self.emails.tell_host("other_reads")
        subjects = [call.kwargs["subject"] for call in self.send_alert.call_args_list]
        self.assertIn(f"all {MAX_WRITES} writes", subjects[0])
        self.assertIn(f"all {MAX_OTHER_READS} other reads", subjects[1])

    def test_one_that_could_not_be_sent_is_sent_with_the_next_refusal(self) -> None:
        self.send_alert.return_value = "failed"
        self.emails.tell_host("writes")
        self.send_alert.return_value = "sent"
        self.emails.tell_host("writes")
        self.emails.tell_host("writes")
        self.assertEqual(self.send_alert.call_count, 2)

    def test_says_what_to_raise(self) -> None:
        self.emails.tell_host("writes")
        body = self.send_alert.call_args.kwargs["body"]
        for expected in (
            "Google Sheets API", "Write requests per minute", "Read requests per minute",
            "request_limits.py",
        ):
            self.assertIn(expected, body)


class TestRefusedByGoogle(_AlertsTestCase):
    def test_cooldown_is_that_of_the_alerts(self) -> None:
        tell_host_google_refused_requests()
        self.assertEqual(
            self.send_alert.call_args.kwargs["key"], "google-too-many-requests",
        )

    def test_says_what_follows_for_a_trade_and_for_a_user_of_the_console(self) -> None:
        tell_host_google_refused_requests()
        body = self.send_alert.call_args.kwargs["body"]
        for expected in (
            "A trade in the trade queue whose write was stopped this way waits a minute",
            "one that was sent without the queue can be lost",
            "A user of the web console who met the refusal was told so",
        ):
            self.assertIn(expected, body)

    def test_advice_is_for_the_api_that_refused_whichever_it_was(self) -> None:
        tell_host_google_refused_requests()
        body = self.send_alert.call_args.kwargs["body"]
        for expected in (
            "The Google Sheets API or the Google Drive API answered",
            "look at the Google Sheets API and at the Google Drive API",
            "For the Sheets API, the quotas are",
            "has no limit for the Drive API",
        ):
            self.assertIn(expected, body)
        # The one figure is the default of the two quotas of the Sheets API.
        self.assertEqual(body.count("300"), 1)
        self.assertIn("(300 each by default)", body)
