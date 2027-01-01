"""Unit tests for the texts of the emails about failing notifiers."""

import unittest

from relay_core.deliveries.trade_queue.failing_notifiers.emails import (
    NotifierToWarnAbout,
    PausedNotifierToTell,
    pause_warning_email,
    paused_email,
)
from relay_core.deliveries.trade_queue.test_support import DAY_S, NOW


def _paused(
    notifier_id: str = "n1", *, after_days: int = 7, waiting: int = 12, since: int | None = NOW,
) -> PausedNotifierToTell:
    return PausedNotifierToTell(
        notifier_id=notifier_id, name=f"Sheet {notifier_id}", failing_since=since,
        paused_at=NOW + after_days * DAY_S, after_days=after_days, waiting_trade_count=waiting,
    )


class TestPauseWarningEmail(unittest.TestCase):
    def test_text(self) -> None:
        warned = NotifierToWarnAbout("n1", "Sheet n1", NOW, NOW + 7 * DAY_S)
        subject, body = pause_warning_email([warned])
        self.assertEqual(
            subject, "[relayport] Sheet n1 will be paused if no trade can be written",
        )
        self.assertEqual(body, (
            "These notifiers have not written a trade since they began to fail:\n\n"
            "Sheet n1 (n1): failing since 2027-01-15 08:00 UTC, paused after 2027-01-22 08:00 UTC\n\n"
            "RelayPort pauses a notifier that fails for this long. Trades that arrive while it "
            "is paused are not written, now or later.\n\n"
            "To keep it running, open the notifier in the web console, which shows the problem, "
            "and fix it. One written trade is enough. A test row does not count.\n\n"
            "The trades and the errors are not in this email.\n"
        ))

    def test_several(self) -> None:
        subject, body = pause_warning_email([
            NotifierToWarnAbout(notifier_id, f"Sheet {notifier_id}", NOW, NOW + 7 * DAY_S)
            for notifier_id in ("n1", "n2")
        ])
        self.assertEqual(
            subject, "[relayport] 2 notifiers will be paused if no trade can be written",
        )
        self.assertIn("Sheet n1 (n1): failing", body)
        self.assertIn("Sheet n2 (n2): failing", body)


class TestPausedEmail(unittest.TestCase):
    def test_text(self) -> None:
        subject, body = paused_email([_paused()], relay_ids_without_notifier=["ibkr", "kraken"])
        self.assertEqual(
            subject,
            "[relayport] Sheet n1 was paused: no trade could be written for 7 days",
        )
        self.assertEqual(body, (
            "RelayPort paused these notifiers:\n\n"
            "Sheet n1 (n1): failing since 2027-01-15 08:00 UTC, paused on 2027-01-22 08:00 UTC, "
            "12 trades still wait\n\n"
            "New trades are not written to them, now or later. Trades that still wait are kept "
            "until their time is up. Trades of a notifier that keeps none are not sent again.\n\n"
            "These relays now have no enabled notifier, so their trades are sent nowhere: "
            "ibkr, kraken\n\n"
            "To start again, fix the problem shown in the web console and turn the notifier on. "
            "The trades that still wait are then written.\n\n"
            "The trades and the errors are not in this email.\n"
        ))

    def test_relays_are_named_only_when_one_is_left_without(self) -> None:
        _, body = paused_email([_paused()], relay_ids_without_notifier=[])
        self.assertNotIn("sent nowhere", body)

    def test_count_of_what_waits_is_proper_english(self) -> None:
        for count, text in ((0, "no trade waits"), (1, "1 trade still waits")):
            _, body = paused_email([_paused(waiting=count)], relay_ids_without_notifier=[])
            self.assertIn(f"UTC, {text}\n", body)

    def test_first_failure_that_is_not_known_any_more_is_left_out(self) -> None:
        _, body = paused_email([_paused(since=None)], relay_ids_without_notifier=[])
        self.assertIn("Sheet n1 (n1): paused on", body)

    def test_several_name_their_days_only_when_they_are_the_same(self) -> None:
        for second_days, end in ((7, " for 7 days"), (30, "")):
            subject, _ = paused_email(
                [_paused(), _paused("n2", after_days=second_days)],
                relay_ids_without_notifier=[],
            )
            self.assertEqual(
                subject,
                f"[relayport] 2 notifiers were paused: no trade could be written{end}",
            )


if __name__ == "__main__":
    unittest.main()
