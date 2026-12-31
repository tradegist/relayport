"""Unit tests for the Google Sheet notifier: what it asks for, and in which order."""

import contextlib
import json
import os
from unittest.mock import MagicMock, patch

import httpx

from relay_core.deliveries.trade_queue.test_support import (
    IBKR,
    OWNER,
    QueueTestCase,
    make_trades,
    send_failure,
)
from relay_core.notifier.google_sheet.notifier import GoogleSheetNotifier
from relay_core.notifier.google_sheet.record import build_google_sheet_notifier
from relay_core.notifier.google_sheet.sheet_access import (
    CheckedSheet,
    SheetTarget,
    find_sheet_access,
    register_sheet_access,
)
from relay_core.notifier.google_sheet.test_support import (
    CELL,
    FILE_NAME,
    SHEET_NAME,
    FakeCodeRuns,
    FakeSheetAccess,
    make_record,
)
from relay_core.notifier.queued_notifier import (
    DIRECT_SEND_LIMIT_S,
    PartMustWaitError,
    PartOutcome,
    QueuedSendError,
    QueuedTrade,
    UnlimitedWritePlace,
)

_POST = "relay_core.notifier.google_sheet.debug_rows.httpx.post"


class _NotifierTestCase(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.code_runs = FakeCodeRuns()
        patcher = patch(
            "relay_core.deliveries.trade_queue.code_runs.run_user_code", self.code_runs,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.access = FakeSheetAccess()
        register_sheet_access(self.access)
        self.addCleanup(register_sheet_access, None)
        self.notifier: GoogleSheetNotifier = build_google_sheet_notifier(
            make_record(owner_id=OWNER, sheet_id=4, keep_unsent_days=3),
        )
        self.trades = [
            QueuedTrade(trade=trade, broker="ibkr", relay_id=IBKR) for trade in make_trades(2)
        ]


class TestWritingAPart(_NotifierTestCase):
    def test_rows_go_to_the_chosen_sheet_as_the_owner(self) -> None:
        prepared = self.notifier.prepare_part(self.trades, place=UnlimitedWritePlace())
        self.assertEqual(self.access.rows, [])
        self.notifier.write_part(prepared)
        self.notifier.release_part(prepared)
        self.assertEqual(self.access.rows, [["ORD1", CELL], ["ORD2", CELL]])
        self.assertEqual(self.access.held_count, 0)
        self.assertEqual(self.access.prepared_for, [(OWNER, SheetTarget(
            connection_id="connection-1", file_id="file-id-0123456789", sheet_id=4,
        ))])

    def test_google_is_not_asked_when_the_code_fails(self) -> None:
        self.code_runs.errors = [RuntimeError("boom")]
        with self.assertRaises(RuntimeError):
            self.notifier.prepare_part(self.trades, place=UnlimitedWritePlace())
        self.assertEqual(self.access.prepared_for, [])

    def test_code_and_google_share_a_limited_time(self) -> None:
        now = {"s": 100.0}

        def take_six_seconds() -> None:
            now["s"] += 6

        self.code_runs.before_run = take_six_seconds
        with patch(
            "relay_core.notifier.google_sheet.notifier.time.monotonic", lambda: now["s"],
        ):
            self.notifier.prepare_part(self.trades, place=UnlimitedWritePlace(), limit_s=10.0)
            self.assertEqual(self.access.prepare_limits_s, [4.0])
            with self.assertRaises(QueuedSendError) as raised:
                self.notifier.prepare_part(self.trades, place=UnlimitedWritePlace(), limit_s=5.0)
        self.assertEqual(raised.exception.outcome, "not_sent")
        self.assertEqual(len(self.access.prepared_for), 1)

    def test_without_google_the_notifier_builds_and_a_part_fails(self) -> None:
        """Nobody registered the access: the relay runs, and the host is told."""
        register_sheet_access(None)
        self.assertIsNone(find_sheet_access())
        notifier = build_google_sheet_notifier(make_record(owner_id=OWNER))
        with self.assertRaises(QueuedSendError) as raised:
            notifier.prepare_part(self.trades, place=UnlimitedWritePlace())
        self.assertEqual(
            (raised.exception.outcome, raised.exception.cause), ("not_sent", "server"),
        )

    def test_building_asks_nobody(self) -> None:
        with patch.object(self.access, "prepare_append") as prepare, \
             patch.object(self.access, "check_target") as check:
            build_google_sheet_notifier(make_record(owner_id=OWNER, enabled=False))
        prepare.assert_not_called()
        check.assert_not_called()
        self.assertEqual(self.code_runs.runs, [])

    def test_what_logs_and_emails_show_names_no_file(self) -> None:
        self.assertEqual(self.notifier.destination, "a Google Sheet")
        self.assertEqual(self.notifier.keep_unsent_days, 3)
        shown = repr(self.notifier._config) + repr(self.notifier.prepare_part(self.trades, place=UnlimitedWritePlace()))
        for private in (FILE_NAME, "ZZ-CODE", CELL, "file-id-0123456789"):
            self.assertNotIn(private, shown)


class TestNamesGivenByGoogle(_NotifierTestCase):
    """The names of the file and the sheet are read with each write."""

    _STORE = "relay_core.notifier.google_sheet.notifier.store_names_given_by_google"

    def _write_a_part(self, store_names: MagicMock) -> None:
        # Nothing is held any more when the names are stored.
        store_names.side_effect = lambda *_args: self.assertEqual(self.access.held_count, 0)
        prepared = self.notifier.prepare_part(self.trades, place=UnlimitedWritePlace())
        try:
            self.notifier.write_part(prepared)
            store_names.assert_not_called()
        finally:
            self.notifier.release_part(prepared)

    def test_new_names_are_stored_once_the_part_is_released(self) -> None:
        renamed = CheckedSheet(file_name=FILE_NAME, sheet_name="ZZ-NEW-SHEET-NAME")
        self.access.names = renamed
        with patch(self._STORE) as store_names:
            self._write_a_part(store_names)
        store_names.assert_called_once_with(OWNER, "s1", SheetTarget(
            connection_id="connection-1", file_id="file-id-0123456789", sheet_id=4,
        ), renamed)

    def test_new_names_are_stored_when_the_write_failed_too(self) -> None:
        self.access.names = CheckedSheet(file_name="ZZ-NEW-FILE-NAME", sheet_name=SHEET_NAME)
        self.access.send_errors = [send_failure("refused", "destination")]
        with patch(self._STORE) as store_names, self.assertRaises(QueuedSendError):
            self._write_a_part(store_names)
        store_names.assert_called_once()

    def test_names_that_did_not_change_are_not_stored(self) -> None:
        with patch(self._STORE) as store_names:
            self._write_a_part(store_names)
        store_names.assert_not_called()


class TestTestRow(_NotifierTestCase):
    def test_one_row_with_the_text_only(self) -> None:
        self.notifier.write_test("Test of RelayPort")
        self.assertEqual(self.access.rows, [["Test of RelayPort"]])
        self.assertEqual((self.code_runs.runs, self.access.held_count), ([], 0))

    def test_whole_of_it_has_the_time_of_a_direct_send(self) -> None:
        self.notifier.write_test("x")
        prepare_limit_s, send_limit_s = self.access.prepare_limits_s[0], self.access.send_limits_s[0]
        if prepare_limit_s is None or send_limit_s is None:
            raise AssertionError("a test row has a time limit")
        # The check leaves the write its five seconds.
        self.assertLessEqual(prepare_limit_s, DIRECT_SEND_LIMIT_S - 5)
        self.assertLessEqual(send_limit_s, DIRECT_SEND_LIMIT_S)

    def test_token_that_ended_is_tried_once_more(self) -> None:
        ended = QueuedSendError(
            "x", reason="x", outcome="refused", cause="destination", can_retry_now=True,
        )
        self.access.send_errors = [ended]
        self.notifier.write_test("x")
        self.assertEqual(self.access.rows, [["x"]])
        self.access.send_errors = [ended, ended]
        with self.assertRaises(QueuedSendError):
            self.notifier.write_test("x")
        self.assertEqual(self.access.held_count, 0)

    def test_other_failures_are_not_tried_again(self) -> None:
        self.access.send_errors = [send_failure("no_answer", "destination")]
        with self.assertRaises(QueuedSendError):
            self.notifier.write_test("x")
        self.assertEqual((self.access.rows, self.access.held_count), ([], 0))

    def test_file_in_use_is_told_to_the_user(self) -> None:
        self.access.prepare_errors = [PartMustWaitError(5)]
        with self.assertRaises(QueuedSendError) as raised:
            self.notifier.write_test("x")
        self.assertIn("Try again in a few seconds", raised.exception.test_detail)

    def test_limit_of_a_minute_is_told_to_the_user(self) -> None:
        self.access.place_errors = [PartMustWaitError(40, reached_limit="writes_per_minute")]
        with self.assertRaises(QueuedSendError) as raised:
            self.notifier.write_test("x")
        self.assertEqual(raised.exception.test_detail, (
            "Not added: too many rows were sent in the last minute. Try again in a minute"
        ))
        self.assertEqual((raised.exception.outcome, self.access.prepared_for), ("not_sent", []))

    def test_place_is_released_whatever_happens(self) -> None:
        for errors in ([], [send_failure("refused", "destination")]):
            self.access.send_errors = list(errors)
            with contextlib.suppress(QueuedSendError):
                self.notifier.write_test("x")
            self.assertEqual(self.access.held_place_count, 0)


class TestDebugInbox(_NotifierTestCase):
    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "inbox"})
        env.start()
        self.addCleanup(env.stop)

    def _write(self, answer: httpx.Response | Exception) -> MagicMock:
        with patch(_POST, side_effect=[answer]) as post:
            prepared = self.notifier.prepare_part(self.trades, place=UnlimitedWritePlace())
            try:
                self.notifier.write_part(prepared)
            finally:
                self.notifier.release_part(prepared)
        return post

    def test_rows_go_there_and_google_is_not_contacted(self) -> None:
        post = self._write(httpx.Response(200))
        self.assertEqual(post.call_args.args, ("http://debug:9000/debug/webhook/inbox",))
        self.assertEqual(json.loads(json.dumps(post.call_args.kwargs["json"])), {
            "notifier": "google_sheet", "notifierId": "s1",
            "rows": [["ORD1", CELL], ["ORD2", CELL]],
        })
        self.assertEqual(self.access.prepared_for, [])

    def test_test_row_goes_there_too(self) -> None:
        with patch(_POST, return_value=httpx.Response(200)) as post:
            self.notifier.write_test("x")
        self.assertEqual(post.call_args.kwargs["json"]["rows"], [["x"]])
        self.assertEqual(self.access.prepared_for, [])

    def test_failures(self) -> None:
        cases: list[tuple[httpx.Response | Exception, PartOutcome, str]] = [
            (httpx.ConnectError("ZZ-URL"), "not_sent", "Debug inbox: ConnectError"),
            (httpx.ReadTimeout("ZZ-URL"), "no_answer", "Debug inbox: ReadTimeout"),
            (httpx.Response(500), "refused", "Debug inbox: HTTP 500"),
        ]
        for answer, outcome, reason in cases:
            with self.subTest(reason), self.assertRaises(QueuedSendError) as raised:
                self._write(answer)
            self.assertEqual(
                (raised.exception.outcome, raised.exception.reason), (outcome, reason),
            )
            self.assertNotIn("ZZ", str(raised.exception))
