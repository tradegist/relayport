"""Unit tests for writing to a sheet: what each failure means for the trades.

``_FAILURES_BEFORE_THE_WRITE`` and ``_FAILURES_OF_THE_WRITE`` are the table of
the failures that Google can cause, one case per row.
"""

import importlib
import sqlite3
import time
import unittest.mock
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import httpx

from integrations.google.file_turns import FileTurns
from integrations.google.request_limits import (
    MAX_OTHER_READS_PER_ACCOUNT,
    MAX_WRITES_PER_ACCOUNT,
)
from integrations.google.sheet_access import GoogleSheetAccess
from integrations.google.sheets import APPEND_DEADLINE_S
from integrations.google.test_connections import GoogleConnectionsTestCase
from integrations.google.test_support import CLIENT, drive_error, sheets_error
from relay_core.console_db.test_support import ADMIN_OWNER_ID, USER_OWNER_ID
from relay_core.notifier.google_sheet.sheet_access import (
    SheetAppend,
    SheetCheckError,
    SheetProblem,
    SheetTarget,
)
from relay_core.notifier.queued_notifier import (
    FailureCause,
    PartMustWaitError,
    PartOutcome,
    QueuedSendError,
    UnlimitedWritePlace,
    WritePlace,
)
from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.reply import Cell

_FILE = "file-id-0123456789"
_ROWS: list[list[Cell]] = [["ZZ-CELL", 1.5]]
_SHEETS_OF_GOOGLE: list[dict[str, object]] = [{"properties": {"sheetId": 0, "title": "Sheet1", "sheetType": "GRID"}}]
_OTHER_SHEET: list[dict[str, object]] = [{"properties": {"sheetId": 5, "title": "Other", "sheetType": "GRID"}}]
_PROTECTED_SHEET = [{**_SHEETS_OF_GOOGLE[0], "protectedRanges": [{"range": {}}]}]
_RENAMED_SHEET: list[dict[str, object]] = [{"properties": {"sheetId": 0, "title": "ZZ-RENAMED", "sheetType": "GRID"}}]


class _SheetAccessTestCase(GoogleConnectionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.connection_id = self.connect_account()
        self.file = self.account.files[_FILE]
        self.now_of_turns = 100.0
        self.access = self.make_access()
        # Of the requests that a test makes, not those of the sign-in.
        self.google.calls.clear()

    def make_access(self, *, has_client: bool = True) -> GoogleSheetAccess:
        """One that has no access token in memory yet."""
        self.connections = self.make_connections(CLIENT if has_client else None)
        return GoogleSheetAccess(
            self.connections, FileTurns(monotonic=lambda: self.now_of_turns),
        )

    def target(self, sheet_id: int = 0) -> SheetTarget:
        return SheetTarget(connection_id=self.connection_id, file_id=_FILE, sheet_id=sheet_id)

    def prepare(
        self, rows: Sequence[Sequence[Cell]] = _ROWS, *, limit_s: float | None = None,
    ) -> SheetAppend:
        return self.access.prepare_append(ADMIN_OWNER_ID, self.target(), rows, place=UnlimitedWritePlace(), limit_s=limit_s)

    def error_of_prepare(self) -> QueuedSendError:
        with self.assertRaises(QueuedSendError) as raised:
            self.prepare()
        return raised.exception

    def error_of_send(self) -> QueuedSendError:
        append = self.prepare()
        try:
            with self.assertRaises(QueuedSendError) as raised:
                append.send(limit_s=None)
        finally:
            append.release()
            # Past the pause between two writes to a file.
            self.now_of_turns += 10
        return raised.exception


@dataclass(frozen=True)
class _Failure:
    name: str
    cause_it: Callable[[_SheetAccessTestCase], None]
    outcome: PartOutcome
    cause: FailureCause
    # A part of what its owner reads, and what the logs and emails hold.
    owner_reads: str
    reason: str
    can_retry_now: bool = False
    # The host was told by ``GoogleConnections``.
    is_reported: bool = False
    # Its owner can do something about it.
    counts_towards_pause: bool = True


def _google_answers(
    endpoint: str, answer: httpx.Response | Exception,
) -> Callable[[_SheetAccessTestCase], None]:
    return lambda test: test.google.answer(endpoint, answer)


def _file_becomes(**properties: object) -> Callable[[_SheetAccessTestCase], None]:
    def change(test: _SheetAccessTestCase) -> None:
        for name, value in properties.items():
            setattr(test.file, name, value)
    return change


def _just_before_the_write(
    change: Callable[[_SheetAccessTestCase], None],
) -> Callable[[_SheetAccessTestCase], None]:
    """*change* happens after the file was checked."""
    def cause(test: _SheetAccessTestCase) -> None:
        test.google.before["append"] = lambda: change(test)
    return cause


def _lose_the_client(test: _SheetAccessTestCase) -> None:
    test.access = test.make_access(has_client=False)


def _refuse_the_rows_and_lose_the_console_db(test: _SheetAccessTestCase) -> None:
    """The console db cannot be read from the moment Google refuses the rows."""
    def refuse() -> httpx.Response:
        patcher = unittest.mock.patch(
            "integrations.google.connections.connect",
            side_effect=sqlite3.OperationalError("ZZ-PATH"),
        )
        patcher.start()
        test.addCleanup(patcher.stop)
        return sheets_error(400, "INVALID_ARGUMENT")

    test.google.before["append"] = refuse


_CLIENT_REFUSED = httpx.Response(401, json={"error": "invalid_client"})
_UNAVAILABLE = "Google did not answer as expected"

_FAILURES_BEFORE_THE_WRITE = [
    _Failure("no Google client is set", _lose_the_client,
             "not_sent", "server", "Google is not set up", "Google is not set up",
             counts_towards_pause=False),
    _Failure("Google refuses the client", _google_answers("refresh", _CLIENT_REFUSED),
             "not_sent", "server", "refuses this RelayPort",
             "Google: HTTP 401 invalid_client", is_reported=True,
             counts_towards_pause=False),
    _Failure("the API is off", _google_answers("file", drive_error(403, "accessNotConfigured")),
             "not_sent", "server", "refuses this RelayPort",
             "Google: HTTP 403 accessNotConfigured", is_reported=True,
             counts_towards_pause=False),
    _Failure("the access ended", lambda test: test.google.end_access(test.account),
             "not_sent", "destination", "Reconnect it", "Google access ended", is_reported=True),
    _Failure("the account was disconnected",
             lambda test: test.connections.disconnect(ADMIN_OWNER_ID, test.connection_id),
             "not_sent", "destination", "Choose the Google Sheet again",
             "Google account disconnected"),
    _Failure("the token has no answer", _google_answers("refresh", httpx.ReadTimeout("ZZ-URL")),
             "not_sent", "destination", _UNAVAILABLE, "Google: no answer (ReadTimeout)",
             counts_towards_pause=False),
    _Failure("the token is refused for now", _google_answers("refresh", httpx.Response(503)),
             "not_sent", "destination", _UNAVAILABLE, "Google: HTTP 503 from the token endpoint",
             counts_towards_pause=False),
    _Failure("Drive is not reached", _google_answers("file", httpx.ConnectError("ZZ-URL")),
             "not_sent", "destination", _UNAVAILABLE, "Google: no answer (ConnectError)",
             counts_towards_pause=False),
    _Failure("Drive fails", _google_answers("file", drive_error(500, "internalError")),
             "not_sent", "destination", _UNAVAILABLE, "Google: HTTP 500",
             counts_towards_pause=False),
    _Failure("Drive refuses each new token",
             _google_answers("file", drive_error(401, "authError")),
             "not_sent", "destination", _UNAVAILABLE,
             "Google: a new access token is refused (HTTP 401 authError)",
             counts_towards_pause=False),
    _Failure("the file is gone", lambda test: test.account.files.clear(),
             "not_sent", "destination", "cannot open this file", "The Google Sheet cannot be used"),
    _Failure("the file was never chosen", lambda test: test.account.picked.clear(),
             "not_sent", "destination", "cannot open this file", "The Google Sheet cannot be used"),
    _Failure("the file is in the bin", _file_becomes(trashed=True),
             "not_sent", "destination", "in the bin", "The Google Sheet cannot be used"),
    _Failure("the file is view-only", _file_becomes(can_edit=False),
             "not_sent", "destination", "only view", "The Google Sheet cannot be used"),
    _Failure("the sheet was deleted", _file_becomes(sheets=_OTHER_SHEET),
             "not_sent", "destination", "This sheet is gone", "The sheet cannot be used"),
    _Failure("the sheet is protected", _file_becomes(sheets=_PROTECTED_SHEET),
             "not_sent", "destination", "This sheet is protected", "The sheet cannot be used"),
    _Failure("Sheets fails", _google_answers("sheets", sheets_error(500, "INTERNAL")),
             "not_sent", "destination", _UNAVAILABLE, "Google: HTTP 500",
             counts_towards_pause=False),
    _Failure("Sheets gives no answer", _google_answers("sheets", httpx.ReadTimeout("ZZ-URL")),
             "not_sent", "destination", _UNAVAILABLE, "Google: no answer (ReadTimeout)",
             counts_towards_pause=False),
]

_FAILURES_OF_THE_WRITE = [
    _Failure("the sheet was just deleted",
             _just_before_the_write(_file_becomes(sheets=_OTHER_SHEET)),
             "refused", "destination", "This sheet is gone", "The sheet cannot be used"),
    _Failure("the sheet was just protected",
             _just_before_the_write(_file_becomes(sheets=_PROTECTED_SHEET)),
             "refused", "destination", "This sheet is protected", "The sheet cannot be used"),
    _Failure("the sheet was just renamed",
             _just_before_the_write(_file_becomes(sheets=_RENAMED_SHEET)),
             "refused", "destination", "Google refused the rows", "Google: HTTP 400"),
    _Failure("the rows are refused",
             _google_answers("append", sheets_error(400, "INVALID_ARGUMENT")),
             "refused", "destination", "Google refused the rows", "Google: HTTP 400"),
    _Failure("the rows are refused and the console db cannot be read",
             _refuse_the_rows_and_lose_the_console_db,
             "refused", "destination", "Google refused the rows", "Google: HTTP 400"),
    _Failure("the file became view-only", _just_before_the_write(_file_becomes(can_edit=False)),
             "refused", "destination", "only view", "The Google Sheet cannot be used"),
    _Failure("the file went away",
             _just_before_the_write(lambda test: test.account.files.clear()),
             "refused", "destination", "cannot open this file", "The Google Sheet cannot be used"),
    _Failure("a failure of Sheets", _google_answers("append", sheets_error(500, "INTERNAL")),
             "refused", "destination", _UNAVAILABLE, "Google: HTTP 500",
             counts_towards_pause=False),
    _Failure("the API went off",
             _google_answers("append", drive_error(403, "accessNotConfigured")),
             "refused", "server", "refuses this RelayPort",
             "Google: HTTP 403 accessNotConfigured",
             counts_towards_pause=False),
    _Failure("the token ended",
             _just_before_the_write(lambda test: test.google.access_tokens.clear()),
             "refused", "destination", _UNAVAILABLE, "Google: HTTP 401", can_retry_now=True,
             counts_towards_pause=False),
    _Failure("Sheets is not reached", _google_answers("append", httpx.ConnectError("ZZ-URL")),
             "not_sent", "destination", _UNAVAILABLE, "Google: no answer (ConnectError)",
             counts_towards_pause=False),
    _Failure("no answer", _google_answers("append", httpx.ReadTimeout("ZZ-URL")),
             "no_answer", "destination", "The rows may be in", "Google: no answer (ReadTimeout)"),
    *(
        _Failure(f"HTTP {status}", _google_answers("append", httpx.Response(status)),
                 "no_answer", "destination", "The rows may be in", f"Google: HTTP {status}")
        for status in (502, 503, 504)
    ),
]


class TestFailures(_SheetAccessTestCase):
    def _assert_failure(self, failure: _Failure, error: QueuedSendError) -> None:
        self.assertEqual(
            (error.outcome, error.cause, error.reason, error.can_retry_now, error.is_reported,
             error.counts_towards_pause),
            (failure.outcome, failure.cause, failure.reason, failure.can_retry_now,
             failure.is_reported, failure.counts_towards_pause),
        )
        self.assertIn(failure.owner_reads, error.owner_detail)
        for text in (str(error), error.reason):
            for private in ("ZZ-", _FILE, self.account.email, self.connection_id):
                self.assertNotIn(private, text)
        self.assertEqual(self.send_alert.call_count, int(failure.is_reported))

    def _start_over(self) -> None:
        """Give a case a Google and a db of its own."""
        self.doCleanups()
        self.setUp()

    def test_before_the_write_nothing_is_sent(self) -> None:
        for failure in _FAILURES_BEFORE_THE_WRITE:
            with self.subTest(failure.name):
                self._start_over()
                failure.cause_it(self)
                self._assert_failure(failure, self.error_of_prepare())
                self.assertEqual(self.google.calls["append"], 0)
                self.assertEqual(self.file.rows, {})
                # The turn of the file was not kept.
                self.access._turns.take(_FILE, wait_limit_s=0)

    def test_of_the_write(self) -> None:
        for failure in _FAILURES_OF_THE_WRITE:
            with self.subTest(failure.name):
                self._start_over()
                failure.cause_it(self)
                self._assert_failure(failure, self.error_of_send())
                # One request, whatever Google says.
                self.assertEqual(self.google.calls["append"], 1)
                self.assertEqual(self.file.rows, {})

    def test_answer_that_is_lost_leaves_the_rows_in_the_sheet(self) -> None:
        def lose_answer() -> None:
            raise httpx.ReadTimeout("ZZ-URL")

        self.google.after["append"] = lose_answer
        self.assertEqual(self.error_of_send().outcome, "no_answer")
        self.assertEqual(len(self.file.rows[0]), 1)

    def test_why_rows_are_refused_can_stay_unknown(self) -> None:
        def refuse() -> httpx.Response:
            self.google.answer("sheets", httpx.Response(503))
            return sheets_error(400, "INVALID_ARGUMENT")

        self.google.before["append"] = refuse
        error = self.error_of_send()
        self.assertEqual((error.outcome, error.reason), ("refused", "Google: HTTP 400"))

    def test_console_db_that_cannot_be_read_is_the_hosts(self) -> None:
        with unittest.mock.patch(
            "integrations.google.connections.connect",
            side_effect=sqlite3.OperationalError("ZZ-PATH"),
        ):
            error = self.error_of_prepare()
        self.assertEqual((error.outcome, error.cause), ("not_sent", "server"))
        self.assertNotIn("ZZ-PATH", f"{error} {error.reason} {error.owner_detail}")


class TestAppend(_SheetAccessTestCase):
    def test_requests_of_a_part(self) -> None:
        """Two checks and the write. The token is asked for once an hour."""
        for _ in range(2):
            append = self.prepare()
            append.send(limit_s=None)
            append.release()
            self.now_of_turns += 10
        self.assertEqual(
            {name: self.google.calls[name] for name in ("refresh", "file", "append", "sheets")},
            {"refresh": 1, "file": 2, "append": 2, "sheets": 2},
        )
        self.assertEqual(len(self.file.rows[0]), 2)

    def test_rows_follow_the_sheet_when_its_name_goes_to_another(self) -> None:
        self.file.sheets = [
            {"properties": {"sheetId": 9, "title": "Sheet1", "sheetType": "GRID"}},
            *_RENAMED_SHEET,
        ]
        append = self.prepare()
        append.send(limit_s=None)
        self.assertEqual({key: len(rows) for key, rows in self.file.rows.items()}, {0: 1})

    def test_refused_token_is_replaced_before_the_write(self) -> None:
        self.prepare().release()
        self.google.access_tokens.clear()
        append = self.prepare()
        append.send(limit_s=None)
        self.assertEqual((self.google.calls["refresh"], self.google.calls["append"]), (2, 1))

    def test_token_refused_by_the_write_is_not_used_again(self) -> None:
        self.google.before["append"] = lambda: self.google.access_tokens.clear()
        self.error_of_send()
        self.google.before.clear()
        checks = self.google.calls["file"]
        append = self.prepare()
        append.send(limit_s=None)
        # The dropped token was not tried first.
        self.assertEqual(self.google.calls["file"], checks + 1)
        self.assertEqual(len(self.file.rows[0]), 1)

    def test_token_of_someone_else_is_not_dropped(self) -> None:
        self.prepare().release()
        self.connections.drop_access_token(ADMIN_OWNER_ID, self.connection_id, "another")
        self.prepare().release()
        self.assertEqual(self.google.calls["refresh"], 1)

    def test_another_users_connection_is_as_good_as_gone(self) -> None:
        with self.assertRaises(QueuedSendError) as raised:
            self.access.prepare_append(USER_OWNER_ID, self.target(), _ROWS, place=UnlimitedWritePlace(), limit_s=None)
        self.assertEqual(raised.exception.reason, "Google account disconnected")
        self.assertEqual(self.google.calls["file"], 0)


class TestFileTurn(_SheetAccessTestCase):
    def setUp(self) -> None:
        super().setUp()
        wait = unittest.mock.patch("integrations.google.sheet_access._FILE_TURN_WAIT_S", 0.0)
        wait.start()
        self.addCleanup(wait.stop)

    def test_two_users_with_the_same_file_take_turns(self) -> None:
        users_connection = self.connect_account(USER_OWNER_ID)
        users_target = SheetTarget(connection_id=users_connection, file_id=_FILE, sheet_id=0)
        append = self.prepare()
        with self.assertRaises(PartMustWaitError) as raised:
            self.access.prepare_append(USER_OWNER_ID, users_target, _ROWS, place=UnlimitedWritePlace(), limit_s=None)
        self.assertEqual(raised.exception.wait_s, 5.0)
        append.send(limit_s=None)
        append.release()
        # One request per second for a file.
        with self.assertRaises(PartMustWaitError):
            self.access.prepare_append(USER_OWNER_ID, users_target, _ROWS, place=UnlimitedWritePlace(), limit_s=None)
        self.now_of_turns += 1
        self.access.prepare_append(USER_OWNER_ID, users_target, _ROWS, place=UnlimitedWritePlace(), limit_s=None).release()

    def test_part_that_was_not_written_leaves_no_pause(self) -> None:
        self.prepare().release()
        self.prepare().release()

    def test_failed_write_leaves_a_pause(self) -> None:
        self.google.answer("append", sheets_error(500, "INTERNAL"))
        append = self.prepare()
        with self.assertRaises(QueuedSendError):
            append.send(limit_s=None)
        append.release()
        with self.assertRaises(PartMustWaitError):
            self.prepare()


class TestTimeLimits(_SheetAccessTestCase):
    def test_every_request_gets_no_more_than_what_is_left(self) -> None:
        given: dict[str, float] = {}
        for module, function in (
            ("connections", "refresh_access_token"), ("connections", "check_spreadsheet"),
            ("connections", "check_sheet"), ("sheet_access", "append_rows"),
        ):
            name = f"integrations.google.{module}.{function}"
            original = getattr(importlib.import_module(f"integrations.google.{module}"), function)

            def spy(
                *args: object, _function: str = function,
                _original: Callable[..., object] = original, **options: float,
            ) -> object:
                given[_function] = options["deadline_s"]
                return _original(*args, **options)

            patcher = unittest.mock.patch(name, spy)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.google.answer("append", sheets_error(400, "INVALID_ARGUMENT"))
        append = self.prepare(limit_s=4.0)
        with self.assertRaises(QueuedSendError):
            append.send(limit_s=6.0)
        self.assertEqual(sorted(given), [
            "append_rows", "check_sheet", "check_spreadsheet", "refresh_access_token",
        ])
        self.assertLessEqual(max(given["refresh_access_token"], given["check_spreadsheet"]), 4.0)
        self.assertLessEqual(max(given["append_rows"], given["check_sheet"]), 6.0)

    def test_wait_for_the_file_is_limited(self) -> None:
        for limit_s, longest_wait_s in ((0.5, 0.5), (60.0, 2.0), (None, 2.0)):
            with unittest.mock.patch.object(FileTurns, "take") as take:
                self.prepare(limit_s=limit_s)
            self.assertLessEqual(take.call_args.kwargs["wait_limit_s"], longest_wait_s)

    def test_part_of_the_queue_has_a_minute(self) -> None:
        with unittest.mock.patch("integrations.google.sheet_access.append_rows") as append_rows:
            self.prepare().send(limit_s=None)
        self.assertEqual(append_rows.call_args.kwargs["deadline_s"], APPEND_DEADLINE_S)

    def test_no_write_begins_without_time(self) -> None:
        append = self.prepare()
        with self.assertRaises(QueuedSendError) as raised:
            append.send(limit_s=0.0)
        self.assertEqual(raised.exception.outcome, "not_sent")
        self.assertEqual(self.google.calls["append"], 0)

    def test_wait_for_the_accounts_lock_is_limited(self) -> None:
        """Another thread can hold it for as long as Google takes to refresh the token."""
        account_hash = self.stored()[0].google_account_hash
        began_at = time.monotonic()
        with self.connections._locks.hold(account_hash), \
             self.assertRaises(QueuedSendError) as raised:
            self.prepare(limit_s=0.05)
        self.assertLess(time.monotonic() - began_at, 2)
        self.assertEqual(raised.exception.outcome, "not_sent")


class TestCheckTarget(_SheetAccessTestCase):
    def test_names_come_from_google(self) -> None:
        self.file.name = "Journal"
        checked = self.access.check_target(ADMIN_OWNER_ID, self.target())
        self.assertEqual((checked.file_name, checked.sheet_name), ("Journal", "Sheet1"))
        self.assertEqual((self.google.calls["file"], self.google.calls["sheets"]), (1, 1))

    def test_what_each_refusal_means(self) -> None:
        cases: list[tuple[Callable[[_SheetAccessTestCase], None], SheetProblem, str]] = [
            (_lose_the_client, "not_set_up", "not set up"),
            (_google_answers("refresh", _CLIENT_REFUSED), "client_refused", "refuses"),
            (lambda test: test.google.end_access(test.account), "access_ended", "Reconnect"),
            (lambda test: test.connections.disconnect(ADMIN_OWNER_ID, test.connection_id),
             "not_connected", "not connected"),
            (_file_becomes(trashed=True), "file_refused", "in the bin"),
            (_file_becomes(sheets=[]), "sheet_refused", "This sheet is gone"),
            (_file_becomes(sheets=[{**_SHEETS_OF_GOOGLE[0], "protectedRanges": [{"range": {}}]}]),
             "sheet_refused", "This sheet is protected"),
            (_google_answers("sheets", httpx.Response(503)), "unavailable", _UNAVAILABLE),
            (_google_answers("file", httpx.ReadTimeout("x")), "unavailable", _UNAVAILABLE),
        ]
        for cause_it, problem, user_reads in cases:
            with self.subTest(user_reads):
                self.doCleanups()
                self.setUp()
                cause_it(self)
                with self.assertRaises(SheetCheckError) as raised:
                    self.access.check_target(ADMIN_OWNER_ID, self.target())
                self.assertEqual(raised.exception.problem, problem)
                self.assertIn(user_reads, raised.exception.user_message)

    def test_is_set_up_only_with_a_google_client(self) -> None:
        self.assertTrue(self.access.is_set_up())
        _lose_the_client(self)
        self.assertFalse(self.access.is_set_up())

    def test_connection_of_another_user(self) -> None:
        with self.assertRaises(SheetCheckError) as raised:
            self.access.check_target(USER_OWNER_ID, self.target())
        self.assertEqual(raised.exception.problem, "not_connected")


# The tests of the imported base class run in its own module.
del GoogleConnectionsTestCase


class TestTooManyRequests(_SheetAccessTestCase):
    """Google says so itself: a wait of a minute, not a failure of the notifier."""

    _QUOTA_ANSWERS = (
        ("Drive", "file", drive_error(403, "rateLimitExceeded")),
        ("Drive, for a user", "file", drive_error(403, "userRateLimitExceeded")),
        ("Sheets", "sheets", sheets_error(429, "RESOURCE_EXHAUSTED")),
    )

    def _assert_wait(self, wait: PartMustWaitError) -> None:
        self.assertEqual((wait.wait_s, wait.reached_limit), (60, "writes_per_minute"))

    def _assert_host_was_told_once(self) -> None:
        self.send_alert.assert_called_once()
        email = self.send_alert.call_args.kwargs
        self.assertEqual(email["key"], "google-too-many-requests")
        for private in ("ZZ-", _FILE, self.account.email, self.connection_id):
            self.assertNotIn(private, email["subject"] + email["body"])
        self.send_alert.reset_mock()

    def test_before_the_write(self) -> None:
        for name, endpoint, answer in self._QUOTA_ANSWERS:
            with self.subTest(name):
                self.google.answer(endpoint, answer)
                with self.assertRaises(PartMustWaitError) as raised:
                    self.prepare()
                self._assert_wait(raised.exception)
                self._assert_host_was_told_once()
                self.assertEqual(self.google.calls["append"], 0)
                self.access._turns.take(_FILE, wait_limit_s=0)
                self.access._turns.give_back(_FILE, has_written=False)

    def test_of_the_write(self) -> None:
        for answer in (
            sheets_error(429, "RESOURCE_EXHAUSTED"), drive_error(403, "rateLimitExceeded"),
        ):
            with self.subTest(status=answer.status_code):
                self.google.answer("append", answer)
                append = self.prepare()
                with self.assertRaises(PartMustWaitError) as raised:
                    append.send(limit_s=None)
                self._assert_wait(raised.exception)
                # An email takes time, and the refusal is not recorded yet.
                self.send_alert.assert_not_called()
                append.release()
                self._assert_host_was_told_once()
                self.assertEqual(self.file.rows, {})
                self.now_of_turns += 10

    def test_of_the_look_at_why_rows_were_refused(self) -> None:
        def refuse_the_rows() -> httpx.Response:
            self.google.answer("sheets", sheets_error(429, "RESOURCE_EXHAUSTED"))
            return sheets_error(400, "INVALID_ARGUMENT")

        self.google.before["append"] = refuse_the_rows
        append = self.prepare()
        with self.assertRaises(QueuedSendError) as raised:
            append.send(limit_s=None)
        error = raised.exception
        # The refusal of the rows is what the trades met, and why stays unknown.
        self.assertEqual((error.outcome, error.reason), ("refused", "Google: HTTP 400"))
        self.assertIsNone(error.reached_limit)
        # An email takes time, and the refusal is not recorded yet.
        self.send_alert.assert_not_called()
        append.release()
        self._assert_host_was_told_once()
        self.assertEqual(self.file.rows, {})

    def test_check_of_the_form(self) -> None:
        self.google.answer("sheets", sheets_error(429, "RESOURCE_EXHAUSTED"))
        with self.assertRaises(SheetCheckError) as raised:
            self.access.check_target(ADMIN_OWNER_ID, self.target())
        self.assertEqual(raised.exception.problem, "too_many_requests")
        self._assert_host_was_told_once()


class TestOwnLimits(_SheetAccessTestCase):
    """What counts as a write and as a read. The limits: ``test_request_limits.py``."""

    def take_place(self, owner_id: OwnerId = ADMIN_OWNER_ID, connection_id: str = "") -> WritePlace:
        return self.access.take_write_place(owner_id, SheetTarget(
            connection_id=connection_id or self.connection_id, file_id=_FILE, sheet_id=0,
        ))

    def write(self) -> None:
        """One part, as the queue writes it."""
        place = self.take_place()
        try:
            append = self.access.prepare_append(
                ADMIN_OWNER_ID, self.target(), _ROWS, place=place, limit_s=None,
            )
            try:
                append.send(limit_s=None)
            finally:
                append.release()
                self.now_of_turns += 10
        finally:
            place.release()

    def left_places(self) -> int:
        """How many writes the account has left. Uses them up."""
        for count in range(MAX_WRITES_PER_ACCOUNT + 1):
            try:
                self.take_place().mark_used()
            except PartMustWaitError:
                return count
        raise AssertionError("nothing limits the writes")

    def test_writes_of_an_account_stop_at_its_limit_and_google_is_not_asked(self) -> None:
        for _ in range(MAX_WRITES_PER_ACCOUNT):
            self.write()
        requests = self.google.calls.total()
        with self.assertRaises(PartMustWaitError) as raised:
            self.write()
        self.assertEqual(
            (raised.exception.wait_s, raised.exception.reached_limit), (60, "writes_per_minute"),
        )
        self.assertEqual(self.google.calls.total(), requests)
        # The host can do nothing about the limit of one account.
        self.send_alert.assert_not_called()
        self.monotonic_now += 60
        self.write()

    def test_nothing_that_was_sent_to_google_sheets_leaves_the_place_free(self) -> None:
        self.google.answer("file", drive_error(500, "internalError"))
        with self.assertRaises(QueuedSendError):
            self.write()
        self.assertEqual(self.left_places(), MAX_WRITES_PER_ACCOUNT)

    def test_read_without_its_write_uses_the_place(self) -> None:
        self.file.sheets = _OTHER_SHEET
        with self.assertRaises(QueuedSendError):
            self.write()
        self.assertEqual(self.left_places(), MAX_WRITES_PER_ACCOUNT - 1)

    def test_second_try_after_a_refused_token_uses_a_second_place(self) -> None:
        self.google.before["append"] = lambda: self.google.access_tokens.clear()
        with self.assertRaises(QueuedSendError) as raised:
            self.write()
        self.assertTrue(raised.exception.can_retry_now)
        self.google.before.clear()
        self.write()
        self.assertEqual(self.left_places(), MAX_WRITES_PER_ACCOUNT - 2)

    def test_two_users_with_one_google_account_share_it_and_neither_is_shut_out(self) -> None:
        users_connection = self.connect_account(USER_OWNER_ID)
        self.assertEqual(self.left_places(), MAX_WRITES_PER_ACCOUNT - 5)
        for _ in range(5):
            self.take_place(USER_OWNER_ID, users_connection).mark_used()
        with self.assertRaises(PartMustWaitError):
            self.take_place(USER_OWNER_ID, users_connection)

    def test_reads_of_the_form_do_not_use_up_the_writes(self) -> None:
        for _ in range(MAX_OTHER_READS_PER_ACCOUNT):
            self.access.check_target(ADMIN_OWNER_ID, self.target())
        reads = self.google.calls["sheets"]
        with self.assertRaises(SheetCheckError) as raised:
            self.access.check_target(ADMIN_OWNER_ID, self.target())
        self.assertEqual(raised.exception.problem, "too_many_requests")
        self.assertEqual(self.google.calls["sheets"], reads)
        self.send_alert.assert_not_called()
        self.assertEqual(self.left_places(), MAX_WRITES_PER_ACCOUNT)

    def test_why_rows_were_refused_is_not_asked_without_a_read_left(self) -> None:
        for _ in range(MAX_OTHER_READS_PER_ACCOUNT):
            self.connections.count_other_read(ADMIN_OWNER_ID, self.connection_id)
        self.google.answer("append", sheets_error(400, "INVALID_ARGUMENT"))
        reads = self.google.calls["sheets"]
        error = self.error_of_send()
        self.assertEqual((error.outcome, error.reason), ("refused", "Google: HTTP 400"))
        # The one that came with the write.
        self.assertEqual(self.google.calls["sheets"], reads + 1)
        # Google refused nothing for too many requests: the limit is RelayPort's.
        self.send_alert.assert_not_called()

    def test_restart_forgets_the_last_minute(self) -> None:
        self.assertEqual(self.left_places(), MAX_WRITES_PER_ACCOUNT)
        self.access = self.make_access()
        self.assertEqual(self.left_places(), MAX_WRITES_PER_ACCOUNT)

    def test_account_that_is_gone_or_another_users_takes_nothing(self) -> None:
        for owner_id in (USER_OWNER_ID, ADMIN_OWNER_ID):
            if owner_id == ADMIN_OWNER_ID:
                self.connections.disconnect(ADMIN_OWNER_ID, self.connection_id)
            self.assertIsInstance(self.take_place(owner_id), UnlimitedWritePlace)

    def test_console_db_that_cannot_be_read_is_the_hosts(self) -> None:
        with unittest.mock.patch(
            "integrations.google.connections.connect",
            side_effect=sqlite3.OperationalError("ZZ-PATH"),
        ), self.assertRaises(QueuedSendError) as raised:
            self.take_place()
        self.assertEqual((raised.exception.outcome, raised.exception.cause), ("not_sent", "server"))
