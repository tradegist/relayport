"""Tests for the job that warns about failing notifiers and pauses them.

On real database files, with the real notifier records and a clock the tests
move. The queue's worker runs with a notifier of the tests that has the id of
the stored one.
"""

import asyncio
import os
import sqlite3
import unittest
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

from relay_core import BrokerRelay
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers, RelayPortPause
from relay_core.deliveries.store import DeliveryKey, connect
from relay_core.deliveries.trade_queue.failing_notifiers.pause_job import FailingNotifierPauseJob
from relay_core.deliveries.trade_queue.limits import (
    PAUSE_EMAIL_INTERVAL_S,
    PAUSE_WARNING_S,
    SENDING_GRACE_S,
)
from relay_core.deliveries.trade_queue.notifier_changes import (
    end_waiting_trades_of_deleted_notifier,
)
from relay_core.deliveries.trade_queue.store import NotifierQueueState, OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    IBKR,
    NOW,
    OTHER_OWNER,
    OTHER_RELAY,
    OWNER,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_trade,
    make_trades,
    record_database_work,
)
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.google_sheet.test_support import CELL, CODE, FILE_NAME, make_record
from relay_core.notifier.queued_notifier import QueuedSendError, QueuedTrade, WritePlace
from relay_core.notifier.records import load_records, row_from_record
from relay_core.notifier.relay_scope import apply_notifiers
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import write_transaction

_HOUR_S = 3600
_WARNING = "will be paused"


def _failure() -> QueuedSendError:
    return QueuedSendError(
        "ZZ-ERROR-MESSAGE", reason="The sheet cannot be used", outcome="not_sent",
        cause="destination", counts_towards_pause=True,
    )


def now_iso_at(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class _PauseJobTestCase(QueueTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.relays = {
            relay_id: BrokerRelay(
                id=relay_id, broker="ibkr", name=relay_id, notifiers=[], owner_id=owner_id,
            )
            for relay_id, owner_id in ((IBKR, OWNER), (OTHER_RELAY, OTHER_OWNER))
        }
        self.lock = asyncio.Lock()
        self.job = FailingNotifierPauseJob(self.relays, self.lock, clock=self.clock)

    # ── What is stored ───────────────────────────────────────────────

    def add_notifier(
        self, notifier_id: str = "s1", *, owner_id: OwnerId = OWNER, keep_unsent_days: int = 7,
        relays: list[RelayId] | None = None,
    ) -> None:
        with connect_console_db() as conn:
            notifiers = OwnedNotifiers(conn, owner_id)
            notifiers.insert_notifier(row_from_record(make_record(
                notifier_id, owner_id=owner_id, keep_unsent_days=keep_unsent_days, relays=relays,
            )))
            apply_notifiers(
                self.relays.values(), owner_id=owner_id,
                records=load_records(notifiers.list_notifiers()),
            )

    def row(self, notifier_id: str = "s1", owner_id: OwnerId = OWNER) -> NotifierRow:
        with connect_console_db() as conn:
            row = OwnedNotifiers(conn, owner_id).get_notifier(notifier_id)
        if row is None:
            raise AssertionError(f"Notifier {notifier_id} is gone")
        return row

    def state(self, notifier_id: str = "s1", owner_id: OwnerId = OWNER) -> NotifierQueueState:
        with connect() as conn:
            return OwnedTradeQueue(conn, owner_id).get_notifier_state(notifier_id)

    def fail_once(self, notifier_id: str = "s1", owner_id: OwnerId = OWNER) -> None:
        """A failure that counts, now."""
        with connect() as conn:
            queue = OwnedTradeQueue(conn, owner_id)
            queue.record_counted_failure(
                notifier_id, try_round=queue.get_notifier_state(notifier_id).try_round,
                now=int(self.clock()),
            )

    def do_with_queue(
        self, action: Callable[[OwnedTradeQueue], object], owner_id: OwnerId = OWNER,
    ) -> None:
        with connect() as conn:
            action(OwnedTradeQueue(conn, owner_id))

    # ── Time ─────────────────────────────────────────────────────────

    async def run_at(
        self, seconds: float, *, failing: tuple[tuple[str, OwnerId], ...] = (("s1", OWNER),),
    ) -> None:
        """Let each of *failing* fail once more at *seconds* after NOW, then run the job."""
        self.clock.now = NOW + seconds
        for notifier_id, owner_id in failing:
            self.fail_once(notifier_id, owner_id)
        await self.job.run_once()

    async def fail_until_warned(self) -> None:
        """Fails since NOW, and its owner was warned after 6 days."""
        self.fail_once()
        await self.run_at(6 * DAY_S)
        self.assertEqual(len(self.emails), 1)

    async def fail_until_warned_after(self, days: int) -> None:
        """Fails since NOW, and its owner was warned after *days*."""
        self.fail_once()
        await self.run_at(days * DAY_S)
        self.assertEqual(len(self.emails), 1)

    async def fail_until_paused(self) -> None:
        await self.fail_until_warned()
        await self.run_at(7 * DAY_S)
        self.assertFalse(self.row().enabled)


class TestWorkOfAPass(_PauseJobTestCase):
    """The job runs every minute for as long as a notifier fails."""

    async def test_each_failing_notifier_is_read_once_and_none_is_built(self) -> None:
        for notifier_id in ("s1", "s2"):
            self.add_notifier(notifier_id)
            self.fail_once(notifier_id)
        self.clock.now = NOW + DAY_S
        with patch.object(BaseNotifier, "__init__", return_value=None) as build, \
             record_database_work() as work:
            await self.job.run_once()
        build.assert_not_called()
        self.assertEqual(len(work.find_statements("FROM notifiers WHERE id")), 2)
        # For what fails, and for the emails about pauses.
        self.assertEqual(work.count_opened("console.sqlite"), 2)
        self.assertEqual(work.count_opened("deliveries.sqlite"), 2)
        self.assertEqual(work.write_transaction_count, 0)
        self.assertEqual(self.emails, [])

    async def test_pause_is_decided_from_what_its_transaction_reads(self) -> None:
        """None is built there either, and the days are those of the stored record."""
        self.add_notifier(keep_unsent_days=30)
        await self.fail_until_warned_after(29)
        self.clock.now = NOW + 30 * DAY_S
        self.fail_once()
        with patch(
            "relay_core.deliveries.trade_queue.failing_notifiers.pause_job.apply_notifiers",
        ), patch.object(BaseNotifier, "__init__", return_value=None) as build:
            await self.job.run_once()
        build.assert_not_called()
        self.assertEqual(self.row().relayport_pause, RelayPortPause(
            paused_at=now_iso_at(NOW + 30 * DAY_S), after_days=30,
        ))


class TestWarningAndPause(_PauseJobTestCase):
    async def _assert_paused_after(self, days: int, *, keep_unsent_days: int) -> None:
        self.add_notifier(keep_unsent_days=keep_unsent_days)
        self.fail_once()
        await self.run_at((days - 1) * DAY_S - 1)
        self.assertEqual(self.emails, [])
        await self.run_at((days - 1) * DAY_S)
        self.assertEqual(
            self.email_subjects(),
            ["[relayport] Notifier s1 will be paused if no trade can be written"],
        )
        await self.run_at(days * DAY_S - 1)
        self.assertTrue(self.row().enabled)
        await self.run_at(days * DAY_S)
        row = self.row()
        self.assertFalse(row.enabled)
        self.assertEqual(row.relayport_pause, RelayPortPause(
            paused_at=now_iso_at(NOW + days * DAY_S), after_days=days,
        ))
        self.assertEqual(
            self.email_subjects()[1:],
            [f"[relayport] Notifier s1 was paused: no trade could be written for {days} days"],
        )

    async def test_after_seven_days(self) -> None:
        await self._assert_paused_after(7, keep_unsent_days=7)

    async def test_after_seven_days_for_one_that_keeps_no_trades(self) -> None:
        await self._assert_paused_after(7, keep_unsent_days=0)

    async def test_after_thirty_for_one_that_keeps_trades_for_thirty(self) -> None:
        await self._assert_paused_after(30, keep_unsent_days=30)

    async def test_running_relays_change_at_once(self) -> None:
        self.add_notifier()
        relay = self.relays[IBKR]
        before = relay.notifiers
        self.assertEqual([notifier.instance_label for notifier in before], ["s1"])
        await self.fail_until_paused()
        self.assertEqual(relay.notifiers, [])
        self.assertEqual([paused.id for paused in relay.paused_notifiers], ["s1"])
        # A dispatch that took the list before finishes with it.
        self.assertEqual(len(before), 1)
        self.assertIn("sent nowhere: ibkr", self.emails[-1][1])

    async def test_relay_with_another_notifier_is_not_named(self) -> None:
        self.add_notifier()
        self.add_notifier("s2")
        await self.fail_until_paused()
        self.assertNotIn("sent nowhere", self.emails[-1][1])
        self.assertTrue(self.row("s2").enabled)

    async def test_relay_that_another_pause_left_alone_is_not_named(self) -> None:
        by_hand = RelayId("relay-paused-by-hand")
        self.relays[by_hand] = BrokerRelay(
            id=by_hand, broker="ibkr", name=by_hand, notifiers=[], owner_id=OWNER,
        )
        self.add_notifier(relays=[IBKR])
        self.add_notifier("s2", relays=[by_hand])
        with connect_console_db() as conn:
            notifiers = OwnedNotifiers(conn, OWNER)
            notifiers.update_notifier(replace(self.row("s2"), enabled=False))
            apply_notifiers(
                self.relays.values(), owner_id=OWNER,
                records=load_records(notifiers.list_notifiers()),
            )
        self.assertEqual(self.relays[by_hand].notifiers, [])
        await self.fail_until_paused()
        self.assertIn("sent nowhere: ibkr\n", self.emails[-1][1])
        self.assertNotIn(by_hand, self.emails[-1][1])

    async def test_waiting_trades_stay(self) -> None:
        self.add_notifier(keep_unsent_days=30)
        self.fail_once()
        await self.run_at(29 * DAY_S)
        key = self.queue(RecordingQueuedNotifier("s1", keep_unsent_days=30), make_trades(3))
        await self.run_at(30 * DAY_S)
        self.assertFalse(self.row().enabled)
        self.assertEqual(self.delivery(key)["state"], "waiting")
        self.assertIn("3 trades still wait", self.emails[-1][1])

    async def test_notifier_that_no_longer_fails_recently_is_left_alone(self) -> None:
        """Its trades expired or none came: no try fails any more."""
        self.add_notifier()
        await self.fail_until_warned()
        await self.run_at(7 * DAY_S + 1, failing=())
        await self.run_at(20 * DAY_S, failing=())
        self.assertTrue(self.row().enabled)
        self.assertEqual(len(self.emails), 1)

    async def test_no_warning_for_a_notifier_that_does_not_fail(self) -> None:
        self.add_notifier()
        await self.run_at(99 * DAY_S, failing=())
        self.assertTrue(self.row().enabled)
        self.assertEqual(self.emails, [])

    async def test_success_just_before_the_pause(self) -> None:
        self.add_notifier()
        await self.fail_until_warned()
        key = self.queue(RecordingQueuedNotifier("s1"), [make_trade(1)])
        self.clock.now = NOW + 7 * DAY_S - 1
        self.fail_once()
        self.do_with_queue(lambda queue: queue.record_part_written(key, 0, now=int(self.clock())))
        await self.run_at(7 * DAY_S, failing=())
        self.assertTrue(self.row().enabled)
        # The next failure is the first of a new row of them.
        await self.run_at(7 * DAY_S + 60)
        self.assertTrue(self.row().enabled)
        self.assertEqual(self.state().failing_since, NOW + 7 * DAY_S + 60)

    async def test_more_days_put_the_pause_off(self) -> None:
        self.add_notifier()
        await self.fail_until_warned()
        self.save(keep_unsent_days=30)
        await self.run_at(7 * DAY_S)
        self.assertTrue(self.row().enabled)
        self.assertIsNone(self.state().pause_warning_due_since)
        # It is warned about again, a day before the new time.
        await self.run_at(29 * DAY_S)
        self.assertEqual(len(self.emails), 2)
        await self.run_at(30 * DAY_S)
        self.assertFalse(self.row().enabled)

    async def test_more_days_end_a_warning_whose_email_could_not_be_sent(self) -> None:
        self.add_notifier()
        self.fail_once()
        self.send_alert.return_value = "failed"
        await self.run_at(6 * DAY_S)
        self.assertEqual(len(self.emails), 1)
        self.assertEqual(self.state().pause_warning_due_since, NOW + 6 * DAY_S)
        self.save(keep_unsent_days=30)
        self.send_alert.return_value = "sent"
        await self.run_at(6 * DAY_S + 60)
        # The pause it named is no longer the one that applies.
        self.assertEqual(len(self.emails), 1)
        self.assertIsNone(self.state().pause_warning_due_since)

    def save(self, *, keep_unsent_days: int = 7) -> None:
        """What a save of the form does, without turning the notifier on or off."""
        record = make_record("s1", owner_id=OWNER, keep_unsent_days=keep_unsent_days)
        with connect_console_db() as conn:
            OwnedNotifiers(conn, OWNER).update_notifier(row_from_record(record))
        self.do_with_queue(lambda queue: queue.try_at_once("s1", now=int(self.clock())))

    async def test_saved_or_reconnected_since_its_last_failure(self) -> None:
        self.add_notifier()
        await self.fail_until_warned()
        self.save()
        await self.run_at(7 * DAY_S, failing=())
        self.assertTrue(self.row().enabled)
        # The save repaired nothing: the first failure after it is enough.
        await self.run_at(7 * DAY_S + 60)
        self.assertFalse(self.row().enabled)

    async def test_requested_try_does_not_put_the_pause_off(self) -> None:
        self.add_notifier()
        await self.fail_until_warned()
        self.do_with_queue(lambda queue: queue.try_at_once(
            "s1", now=int(self.clock()), unless_send_unanswered=True,
        ))
        await self.run_at(7 * DAY_S, failing=())
        self.assertFalse(self.row().enabled)


class TestRelayThatWasStopped(_PauseJobTestCase):
    async def test_during_the_day_of_the_warning(self) -> None:
        """It warns first, and pauses a whole day later."""
        self.add_notifier()
        self.fail_once()
        await self.run_at(9 * DAY_S)
        self.assertEqual(len(self.emails), 1)
        self.assertTrue(self.row().enabled)
        self.assertIn("paused after 2027-01-25 08:00 UTC", self.emails[0][1])
        await self.run_at(10 * DAY_S - 1)
        self.assertTrue(self.row().enabled)
        await self.run_at(10 * DAY_S)
        self.assertFalse(self.row().enabled)

    async def test_between_the_pause_and_its_email(self) -> None:
        self.add_notifier()
        await self.fail_until_warned()
        with patch.object(self.job, "_send_pause_emails", side_effect=RuntimeError("ZZ")):
            await self.run_at(7 * DAY_S)
        self.assertFalse(self.row().enabled)
        self.assertEqual(len(self.emails), 1)
        # A new process reads the paused notifier at its start.
        restarted = FailingNotifierPauseJob(self.relays, asyncio.Lock(), clock=self.clock)
        await restarted.run_once()
        await restarted.run_once()
        self.assertEqual(len(self.emails), 2)

    async def test_between_the_commits_to_the_two_files(self) -> None:
        """Only the pause itself matters: it is one commit to the console db."""
        self.add_notifier()
        await self.fail_until_warned()
        real = OwnedTradeQueue.refuse_begun_attempts_without_commit

        def die(queue: OwnedTradeQueue, notifier_id: str) -> None:
            real(queue, notifier_id)
            raise KeyboardInterrupt

        with patch.object(OwnedTradeQueue, "refuse_begun_attempts_without_commit", die), \
             self.assertRaises(KeyboardInterrupt):
            self.clock.now = NOW + 7 * DAY_S
            self.fail_once()
            self.job._pause_sync(OWNER, "s1")
        # Before the commit: nothing happened, and the next pass does all of it.
        self.assertTrue(self.row().enabled)
        await self.job.run_once()
        self.assertFalse(self.row().enabled)


class TestEmails(_PauseJobTestCase):
    async def test_each_is_sent_once(self) -> None:
        self.add_notifier()
        await self.fail_until_paused()
        for minute in range(1, 200):
            await self.run_at(7 * DAY_S + 60 * minute, failing=())
        self.assertEqual(len(self.emails), 2)

    async def test_warning_that_cannot_be_sent_is_tried_again(self) -> None:
        self.add_notifier()
        self.fail_once()
        self.send_alert.return_value = "failed"
        await self.run_at(6 * DAY_S)
        await self.run_at(6 * DAY_S + 60)
        self.assertEqual(len(self.emails), 2)
        self.send_alert.return_value = "sent"
        await self.run_at(6 * DAY_S + 120)
        await self.run_at(6 * DAY_S + 180)
        self.assertEqual(len(self.emails), 3)

    async def test_warning_that_is_never_sent_puts_the_pause_off_by_no_more_than_a_day(
        self,
    ) -> None:
        self.add_notifier()
        self.fail_once()
        self.send_alert.return_value = "failed"
        await self.run_at(6 * DAY_S)
        await self.run_at(6 * DAY_S + PAUSE_WARNING_S)
        self.assertFalse(self.row().enabled)

    async def test_pause_email_that_cannot_be_sent_is_tried_again(self) -> None:
        self.add_notifier()
        await self.fail_until_warned()
        self.send_alert.return_value = "failed"
        await self.run_at(7 * DAY_S)
        self.assertFalse(self.row().enabled)
        self.send_alert.return_value = "sent"
        await self.run_at(7 * DAY_S + 60, failing=())
        await self.run_at(7 * DAY_S + 120, failing=())
        self.assertEqual(len(self.emails), 3)

    async def test_one_warning_covers_every_notifier_that_is_due_within_a_day(self) -> None:
        """They fail for one reason: the account they share."""
        for notifier_id in ("s1", "s2", "s3"):
            self.add_notifier(notifier_id)
        self.fail_once("s1")
        self.clock.now = NOW + DAY_S
        self.fail_once("s2")
        self.clock.now = NOW + DAY_S + 1
        self.fail_once("s3")
        everyone = tuple((notifier_id, OWNER) for notifier_id in ("s1", "s2", "s3"))
        await self.run_at(6 * DAY_S, failing=everyone)
        self.assertEqual(self.email_subjects(), [
            "[relayport] 2 notifiers will be paused if no trade can be written",
        ])
        body = self.emails[0][1]
        self.assertIn("(s1): failing since 2027-01-15 08:00 UTC, paused after 2027-01-22 08:00", body)
        self.assertIn("(s2): failing since 2027-01-16 08:00 UTC, paused after 2027-01-23 08:00", body)
        # The third has its own once it is due.
        await self.run_at(7 * DAY_S + 1, failing=everyone)
        warnings = [subject for subject in self.email_subjects() if _WARNING in subject]
        self.assertEqual(len(warnings), 2)
        self.assertIn("Notifier s3", warnings[1])

    async def test_pauses_of_an_hour_are_in_one_email(self) -> None:
        for notifier_id in ("s1", "s2"):
            self.add_notifier(notifier_id)
        self.fail_once("s1")
        self.clock.now = NOW + 120
        self.fail_once("s2")
        everyone = (("s1", OWNER), ("s2", OWNER))
        await self.run_at(6 * DAY_S, failing=everyone)
        await self.run_at(7 * DAY_S, failing=everyone)
        self.assertEqual((self.row("s1").enabled, self.row("s2").enabled), (False, True))
        await self.run_at(7 * DAY_S + 120, failing=(("s2", OWNER),))
        self.assertFalse(self.row("s2").enabled)
        self.assertEqual(len(self.emails), 2)
        await self.run_at(7 * DAY_S + PAUSE_EMAIL_INTERVAL_S - 1, failing=())
        self.assertEqual(len(self.emails), 2)
        await self.run_at(7 * DAY_S + PAUSE_EMAIL_INTERVAL_S, failing=())
        self.assertEqual(len(self.emails), 3)
        self.assertIn("(s2)", self.emails[2][1])
        self.assertNotIn("(s1)", self.emails[2][1])

    async def test_nothing_private_is_in_them_or_in_the_logs(self) -> None:
        self.add_notifier()
        self.queue(RecordingQueuedNotifier("s1"), make_trades(2))
        await self.fail_until_paused()
        for text in [*self.log_lines, *(text for email in self.emails for text in email)]:
            for private in (CODE, CELL, FILE_NAME, "file-id-0123456789", str(self.tmp_dir)):
                self.assertNotIn(private, text)
        self.assert_nothing_of_a_trade_was_said()


class TestTurnedOnAgain(_PauseJobTestCase):
    def turn_on(self, *, is_queue_told: bool = True) -> None:
        now = int(self.clock())
        with connect_console_db() as conn:
            OwnedNotifiers(conn, OWNER).update_notifier(replace(
                self.row(), enabled=True, relayport_pause=None,
                turned_on_at=now_iso_at(now),
            ))
        if is_queue_told:
            self.do_with_queue(lambda queue: queue.try_at_once("s1", now=now, is_turned_on=True))

    async def _assert_count_starts_again(self, *, is_queue_told: bool) -> None:
        self.add_notifier()
        await self.fail_until_paused()
        self.clock.now = NOW + 8 * DAY_S
        self.turn_on(is_queue_told=is_queue_told)
        await self.run_at(8 * DAY_S, failing=())
        self.assertIsNone(self.state().failing_since)
        await self.run_at(8 * DAY_S + 60)
        self.assertTrue(self.row().enabled)
        self.assertEqual(self.state().failing_since, NOW + 8 * DAY_S + 60)
        await self.run_at(14 * DAY_S + 60)
        await self.run_at(15 * DAY_S + 59)
        self.assertTrue(self.row().enabled)
        await self.run_at(15 * DAY_S + 60)
        self.assertFalse(self.row().enabled)
        # A warning and a pause each time.
        self.assertEqual(len(self.emails), 4)

    async def test_count_starts_again(self) -> None:
        await self._assert_count_starts_again(is_queue_told=True)

    async def test_count_starts_again_when_the_queue_could_not_be_told(self) -> None:
        await self._assert_count_starts_again(is_queue_told=False)

    async def test_failure_after_it_was_turned_on_counts_even_if_the_queue_was_not_told(
        self,
    ) -> None:
        self.add_notifier()
        await self.fail_until_paused()
        self.clock.now = NOW + 8 * DAY_S
        self.turn_on(is_queue_told=False)
        await self.run_at(8 * DAY_S + 60)
        self.assertEqual(self.state().failing_since, NOW + 8 * DAY_S + 60)

    async def test_trades_that_waited_are_written(self) -> None:
        self.add_notifier()
        await self.fail_until_warned()
        written_by = self.stored.save(RecordingQueuedNotifier("s1"), is_enabled=False)
        key = self.queue(written_by, make_trades(2))
        await self.run_at(7 * DAY_S)
        worker = self.make_worker()
        self.work_until_idle(worker)
        self.assertEqual(written_by.write_attempts, [])
        self.stored.save(written_by)
        self.turn_on()
        self.work_until_idle(worker)
        self.assertEqual(self.delivery(key)["state"], "delivered")


class TestRaces(_PauseJobTestCase):
    async def asyncSetUp(self) -> None:
        self.add_notifier()
        await self.fail_until_warned()
        self.clock.now = NOW + 7 * DAY_S
        self.fail_once()

    async def _run_with(self, change: Callable[[], None]) -> None:
        """Run the job; *change* happens once it chose the notifier, before it has the lock."""
        real = self.job._list_to_pause

        def list_then_change(candidates: Any) -> list[tuple[OwnerId, str]]:
            chosen = real(candidates)
            self.assertEqual(chosen, [(OWNER, "s1")])
            change()
            return chosen

        with patch.object(self.job, "_list_to_pause", list_then_change):
            await self.job.run_once()

    async def test_save_or_reconnection_at_the_same_moment(self) -> None:
        await self._run_with(lambda: self.do_with_queue(
            lambda queue: queue.try_at_once("s1", now=int(self.clock())),
        ))
        self.assertTrue(self.row().enabled)
        self.assertEqual(len(self.relays[IBKR].notifiers), 1)

    async def test_trade_written_at_the_same_moment(self) -> None:
        key = self.queue(RecordingQueuedNotifier("s1"), [make_trade(1)])
        await self._run_with(lambda: self.do_with_queue(
            lambda queue: queue.record_part_written(key, 0, now=int(self.clock())),
        ))
        self.assertTrue(self.row().enabled)

    async def test_direct_send_that_succeeds_at_the_same_moment(self) -> None:
        await self._run_with(lambda: self.do_with_queue(
            lambda queue: queue.record_direct_success("s1", now=int(self.clock())),
        ))
        self.assertTrue(self.row().enabled)

    async def test_deletion_at_the_same_moment(self) -> None:
        def delete() -> None:
            with connect_console_db() as conn:
                OwnedNotifiers(conn, OWNER).delete_notifier("s1")
            end_waiting_trades_of_deleted_notifier(OWNER, "s1")

        await self._run_with(delete)
        with connect_console_db() as conn:
            self.assertEqual(OwnedNotifiers(conn, OWNER).list_notifiers(), [])
        self.assertEqual(len(self.emails), 1)

    async def test_pause_by_hand_at_the_same_moment_stays_one_by_hand(self) -> None:
        def pause() -> None:
            with connect_console_db() as conn:
                OwnedNotifiers(conn, OWNER).update_notifier(replace(self.row(), enabled=False))

        await self._run_with(pause)
        self.assertFalse(self.row().enabled)
        self.assertIsNone(self.row().relayport_pause)
        self.assertEqual(len(self.emails), 1)

    async def test_change_in_the_console_is_waited_for(self) -> None:
        """Whoever holds the lock writes and reloads first."""
        await self.lock.acquire()
        running = asyncio.create_task(self.job.run_once())
        for _ in range(20):
            await asyncio.sleep(0.005)
        self.assertTrue(self.row().enabled)
        self.assertFalse(running.done())
        self.lock.release()
        await running
        self.assertFalse(self.row().enabled)

    async def _pause_during_write(self, *, before_send: bool) -> RecordingQueuedNotifier:
        """Have the job run while the worker prepares a part, or while it writes it."""
        loop = asyncio.get_running_loop()

        def run_job(_: object = None) -> None:
            asyncio.run_coroutine_threadsafe(self.job.run_once(), loop).result(10)

        class _RunsJobOncePrepared(RecordingQueuedNotifier):
            def prepare_part(
                self, trades: Sequence[QueuedTrade], *, place: WritePlace,
                limit_s: float | None = None,
            ) -> list[QueuedTrade]:
                prepared = super().prepare_part(trades, place=place, limit_s=limit_s)
                run_job()
                return prepared

        notifier = (
            _RunsJobOncePrepared("s1") if before_send
            else RecordingQueuedNotifier("s1", before_write=run_job)
        )
        self.stored.save(notifier)
        self.key: DeliveryKey = self.queue(notifier, [make_trade(1)])
        await asyncio.to_thread(self.make_worker().work_once)
        return notifier

    async def test_part_that_was_ready_is_not_written_after_the_pause(self) -> None:
        notifier = await self._pause_during_write(before_send=True)
        self.assertFalse(self.row().enabled)
        self.assertEqual(notifier.write_attempts, [])
        self.assertEqual(self.delivery(self.key)["state"], "waiting")
        self.assertEqual(self.parts(self.key)[0]["unanswered_send_count"], 0)

    async def test_write_that_goes_on_is_waited_for(self) -> None:
        notifier = await self._pause_during_write(before_send=False)
        self.assertEqual(notifier.written_order_ids, ["ORD1"])
        self.assertTrue(self.row().enabled)
        # It was written, so the next pass has no reason either.
        await self.job.run_once()
        self.assertTrue(self.row().enabled)

    async def test_direct_send_that_goes_on_is_waited_for_and_one_cut_by_a_crash_is_not(
        self,
    ) -> None:
        now = int(self.clock())
        self.do_with_queue(lambda queue: queue.mark_sending_directly("s1", now=now))
        await self.job.run_once()
        self.assertTrue(self.row().enabled)
        await self.run_at(7 * DAY_S + SENDING_GRACE_S - 1)
        self.assertTrue(self.row().enabled)
        await self.run_at(7 * DAY_S + SENDING_GRACE_S)
        self.assertFalse(self.row().enabled)

    async def test_console_db_that_cannot_be_written(self) -> None:
        with patch.object(
            OwnedNotifiers, "pause_without_commit", side_effect=sqlite3.OperationalError("ZZ"),
        ):
            await self.job.run_once()
        self.assertTrue(self.row().enabled)
        self.assertEqual(len(self.relays[IBKR].notifiers), 1)
        self.assertFalse(any("ZZ" in line for line in self.log_lines))
        self.assertFalse(self.lock.locked())
        await self.job.run_once()
        self.assertFalse(self.row().enabled)

    async def test_deliveries_db_that_cannot_be_committed_after_the_pause(self) -> None:
        """The pause stands, so the relays must follow it."""
        class _FailsToCommit:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self._real = write_transaction(conn)

            def __enter__(self) -> None:
                self._real.__enter__()

            def __exit__(self, *args: object) -> None:
                self._real.__exit__(None, None, None)
                raise sqlite3.OperationalError("disk I/O error")

        with patch(
            "relay_core.deliveries.trade_queue.failing_notifiers.pause_job.write_transaction",
            _FailsToCommit,
        ):
            await self.job.run_once()
        self.assertFalse(self.row().enabled)
        self.assertEqual(self.relays[IBKR].notifiers, [])

    async def test_databases_that_cannot_be_opened_end_no_pass_with_an_error(self) -> None:
        blocker = self.tmp_dir / "not-a-directory"
        blocker.write_text("")
        with patch.dict(os.environ, {"DELIVERIES_DB_PATH": str(blocker / "x.sqlite")}):
            await self.job.run_once()
        self.assertFalse(any("not-a-directory" in line for line in self.log_lines))
        self.assertTrue(self.row().enabled)


class TestOwners(_PauseJobTestCase):
    async def test_one_owner_never_touches_another(self) -> None:
        """Both have a failing notifier; only the first one's fails for long enough."""
        self.add_notifier("s1")
        self.add_notifier("t1", owner_id=OTHER_OWNER)
        self.fail_once("s1")
        self.clock.now = NOW + 3 * DAY_S
        self.fail_once("t1", OTHER_OWNER)
        others_list = self.relays[OTHER_RELAY].notifiers
        both = (("s1", OWNER), ("t1", OTHER_OWNER))
        await self.run_at(6 * DAY_S, failing=both)
        await self.run_at(7 * DAY_S, failing=both)
        self.assertFalse(self.row("s1").enabled)
        self.assertTrue(self.row("t1", OTHER_OWNER).enabled)
        self.assertIs(self.relays[OTHER_RELAY].notifiers, others_list)
        self.assertEqual(self.count_rows("trade_queue_emails", OTHER_OWNER), 0)
        for _, body in self.emails:
            self.assertNotIn("t1", body)
            self.assertNotIn(OTHER_RELAY, body)

    async def test_owner_without_an_address_is_paused_all_the_same(self) -> None:
        self.add_notifier("t1", owner_id=OTHER_OWNER)
        theirs = (("t1", OTHER_OWNER),)
        self.fail_once("t1", OTHER_OWNER)
        await self.run_at(6 * DAY_S, failing=theirs)
        await self.run_at(7 * DAY_S, failing=theirs)
        await self.run_at(7 * DAY_S + 2 * _HOUR_S, failing=())
        self.assertFalse(self.row("t1", OTHER_OWNER).enabled)
        self.assertEqual(self.emails, [])
        said = [line for line in self.log_lines if "only the admin has an address" in line]
        self.assertEqual(len(said), 2)

    async def test_notifier_that_cannot_be_read_hides_no_other(self) -> None:
        self.add_notifier("s1")
        self.add_notifier("t1", owner_id=OTHER_OWNER)
        self.fail_once("t1", OTHER_OWNER)
        self.fail_once("s1")
        with connect_console_db() as conn:
            conn.execute("UPDATE notifiers SET settings = 'ZZ-DAMAGED' WHERE id = 't1'")
            conn.commit()
        await self.run_at(6 * DAY_S, failing=(("s1", OWNER),))
        await self.run_at(7 * DAY_S, failing=(("s1", OWNER),))
        self.assertFalse(self.row("s1").enabled)
        self.assertFalse(any("ZZ-DAMAGED" in line for line in self.log_lines))

    async def test_what_a_deleted_notifier_left_is_forgotten(self) -> None:
        self.fail_once("gone")
        await self.job.run_once()
        self.assertIsNone(self.state("gone").failing_since)


class TestWholeWay(_PauseJobTestCase):
    async def test_failures_of_the_worker_lead_to_the_pause(self) -> None:
        """The worker's own schedule: its last tries come every 6 hours."""
        self.add_notifier(keep_unsent_days=30)
        notifier = self.stored.save(RecordingQueuedNotifier(
            "s1", keep_unsent_days=30, prepare_errors=[_failure() for _ in range(200)],
        ))
        worker = self.make_worker()
        key = self.queue(notifier, [make_trade(1)])
        paused_after_days = None
        for hour in range(31 * 24):
            self.clock.now = NOW + hour * _HOUR_S
            self.work_until_idle(worker)
            await self.job.run_once()
            if not self.row().enabled:
                paused_after_days = hour / 24
                break
        self.assertEqual(paused_after_days, 30)
        self.assertEqual(self.delivery(key)["state"], "waiting")
        self.assertEqual(
            [subject.split(" ", 1)[1] for subject in self.email_subjects()],
            ["Notifier s1: a trade could not be written",
             "Notifier s1 will be paused if no trade can be written",
             "Notifier s1 was paused: no trade could be written for 30 days"],
        )


if __name__ == "__main__":
    unittest.main()
