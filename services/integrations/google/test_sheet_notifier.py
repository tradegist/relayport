"""The Google Sheet notifier as a whole: from a dispatch to the rows in the sheet.

Everything is the product's own but Google, the user code sandbox and the
email service: the stored notifier, the trade queue and its worker, the
direct send, and the connected accounts.
"""

import contextlib
import logging
import os
import threading
import time
import unittest.mock
from collections.abc import Sequence

import httpx

from integrations.google import sheet_access
from integrations.google.connections import GoogleConnections, SignInCode
from integrations.google.console.completed_sign_ins import (
    complete_reconnection,
    complete_spreadsheet_choice,
)
from integrations.google.request_limits import (
    GUARANTEED_WRITES_PER_OWNER,
    MAX_WRITES_PER_ACCOUNT,
    RequestLimits,
)
from integrations.google.settings import GoogleClient
from integrations.google.sheet_access import GoogleSheetAccess
from integrations.google.test_support import (
    CLIENT,
    RETURN_ADDRESS,
    FakeAccount,
    FakeGoogle,
    sheets_error,
    use_fake_google,
)
from relay_core.console.models import GoogleSignInResult
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.console_db.test_support import ADMIN_ID, USER_ID, insert_user
from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    IBKR,
    OTHER_OWNER,
    OWNER,
    SECRET_TEXTS,
    TRADE_PRICE,
    QueueTestCase,
    make_payload,
    make_trade,
    make_trades,
    record_database_work,
)
from relay_core.deliveries.trade_queue.worker import TradeQueueWorker
from relay_core.main import hide_request_urls_in_logs
from relay_core.notifier import NotificationError, notify
from relay_core.notifier.google_sheet.record import (
    GoogleSheetRecord,
    google_sheet_record_from_row,
)
from relay_core.notifier.google_sheet.sheet_access import register_sheet_access
from relay_core.notifier.google_sheet.test_support import (
    CELL,
    CODE,
    FILE_NAME,
    SHEET_NAME,
    FakeCodeRuns,
    make_record,
)
from relay_core.notifier.queued_notifier import SendKind
from relay_core.notifier.records import build_notifier, row_from_record
from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.client import SandboxUnreachableError
from relay_core.user_code_sandbox.reply import UserCodeError
from shared import Trade

_FILE = "file-id-0123456789"
_EMAIL = "person@google.example.com"
_VERIFIER = "verifier"
_WARM = "return ['corrected'];"

_USERS = {OWNER: ADMIN_ID, OTHER_OWNER: USER_ID}


class _SheetNotifierTestCase(QueueTestCase):
    """Two users, a Google account with a spreadsheet, and the real worker."""

    def setUp(self) -> None:
        super().setUp()
        self.google = FakeGoogle()
        fake = use_fake_google(self.google)
        fake.__enter__()
        self.addCleanup(fake.__exit__, None, None, None)
        self.code_runs = FakeCodeRuns()
        for patcher in (
            unittest.mock.patch("integrations.google.connections.send_alert", self.send_alert),
            unittest.mock.patch(
                "relay_core.deliveries.trade_queue.code_runs.run_user_code", self.code_runs,
            ),
            unittest.mock.patch("relay_core.notifier.log_payload"),
            # The pause between two writes to a file has tests of its own.
            unittest.mock.patch("integrations.google.file_turns.MIN_GAP_S", 0.0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        with connect_console_db() as conn:
            insert_user(conn, ADMIN_ID, sign_in_name="admin", is_admin=True)
            insert_user(conn, USER_ID)
        self.account = self.google.add_account(_EMAIL)
        self.file = self.account.add_file(_FILE, name=FILE_NAME)
        self.account.picked.add(_FILE)
        self.start_relay()
        self.addCleanup(register_sheet_access, None)
        self.connection_id = self.connect_account()
        self.clock.now = int(time.time())
        self.google.calls.clear()

    def start_relay(self, client: GoogleClient | None = CLIENT) -> None:
        """What a start does: nothing in memory is left of the one before."""
        self.connections = GoogleConnections(client, limits=RequestLimits(monotonic=self.clock))
        register_sheet_access(GoogleSheetAccess(self.connections))
        self.worker = TradeQueueWorker(clock=self.clock, commit_retry_delay_s=0.0)

    def connect_account(
        self, owner_id: OwnerId = OWNER, account: FakeAccount | None = None,
    ) -> str:
        sign_in = self.sign_in(account or self.account)
        row, _ = self.connections.connect_account(owner_id, sign_in, file_id=_FILE)
        return row.id

    def reconnect(self) -> GoogleSignInResult:
        result = complete_reconnection(
            self.connections, OWNER, self.sign_in(self.account),
            connection_id=self.connection_id,
        )
        self.catch_up_with_real_time()
        return result

    def choose_file(self) -> None:
        complete_spreadsheet_choice(
            self.connections, OWNER, self.sign_in(self.account), file_id=_FILE,
        )
        self.catch_up_with_real_time()

    def catch_up_with_real_time(self) -> None:
        """Bring the worker's clock up to the real second.

        The relay reads the real time for what it queues and for what it makes
        due, which can be a second later than the worker's clock: the worker
        would not find it due yet.
        """
        self.clock.now = max(self.clock.now, int(time.time()))

    def sign_in(self, account: FakeAccount) -> SignInCode:
        return SignInCode(
            code=self.google.issue_code_for_verifier(account, _VERIFIER),
            verifier=_VERIFIER, return_address=RETURN_ADDRESS, began_at=time.monotonic(),
        )

    def save(
        self, notifier_id: str = "s1", *, owner_id: OwnerId = OWNER, connection_id: str = "",
        code: str = CODE, sheet_id: int = 0, keep_unsent_days: int = 7,
        save_last_code_error: bool = True,
    ) -> GoogleSheetRecord:
        """Store a notifier, in place of the one with the same id."""
        record = make_record(
            notifier_id, owner_id=owner_id, connection_id=connection_id or self.connection_id,
            code=code, sheet_id=sheet_id, keep_unsent_days=keep_unsent_days,
            save_last_code_error=save_last_code_error,
        )
        with connect_console_db() as conn:
            notifiers = OwnedNotifiers(conn, owner_id)
            if not notifiers.update_notifier(row_from_record(record)):
                notifiers.insert_notifier(row_from_record(record))
        with connect() as conn:
            # What a save does.
            OwnedTradeQueue(conn, owner_id).try_at_once(notifier_id, now=int(self.clock()))
        return record

    def dispatch(
        self, record: GoogleSheetRecord, trades: Sequence[Trade], *,
        errors: Sequence[str] = (), send_kind: SendKind = "regular",
    ) -> None:
        """What an engine does with *trades*."""
        notify(
            [build_notifier(record)], make_payload(*trades, errors=errors), retry_delay_ms=0,
            relay_id=IBKR, owner_id=record.owner_id,
            record_deliveries=send_kind == "regular", send_kind=send_kind,
        )
        self.catch_up_with_real_time()

    def work(self) -> None:
        self.work_until_idle(self.worker)

    def rows(self, sheet_id: int = 0) -> list[object]:
        """The first cell of each row in the sheet."""
        return [
            next(iter(row[0].values()), None) if row else None for row in self.file.rows[sheet_id]
        ]

    def saved_error(self, notifier_id: str = "s1") -> str | None:
        with connect() as conn:
            saved = OwnedTradeQueue(conn, OWNER).find_code_error(notifier_id)
        return None if saved is None else saved.detail.message

    def states(self) -> list[str]:
        with connect() as conn:
            return [row[0] for row in conn.execute("SELECT state FROM deliveries ORDER BY rowid")]


def _order_ids(count: int, *, first: int = 1) -> list[object]:
    return [f"ORD{number}" for number in range(first, first + count)]


class TestWhatReachesTheSheet(_SheetNotifierTestCase):
    def test_one_row_for_each_trade_in_order(self) -> None:
        self.dispatch(self.save(), make_trades(30))
        self.assertEqual(self.file.rows, {})
        self.work()
        self.assertEqual(self.rows(), _order_ids(30))
        self.assertEqual(self.states(), ["delivered"])
        # Parts of 25 and 5: one run of the code and one write for each.
        self.assertEqual([len(ids) for _, ids in self.code_runs.runs], [25, 5])
        self.assertEqual(self.google.calls["append"], 2)

    def test_turn_opens_each_database_once(self) -> None:
        """From the claim to the record of the write, the run of the code included."""
        self.dispatch(self.save(), make_trades(2))
        with record_database_work() as work:
            self.assertTrue(self.worker.work_once())
        self.assertCountEqual(work.opened_files, ["deliveries.sqlite", "console.sqlite"])
        self.assertEqual(self.states(), ["delivered"])

    def test_look_that_finds_nothing_due_opens_the_deliveries_db_only(self) -> None:
        self.assertEqual(self.states(), [])
        with record_database_work() as work:
            self.assertFalse(self.worker.work_once())
        self.assertEqual(work.opened_files, ["deliveries.sqlite"])
        self.assertEqual(work.write_transaction_count, 0)

    def test_direct_send_opens_the_deliveries_db_once(self) -> None:
        record = self.save(keep_unsent_days=0)
        with record_database_work() as work:
            self.dispatch(record, make_trades(2))
        self.assertEqual(work.count_opened("deliveries.sqlite"), 1)
        self.assertEqual(self.states(), ["delivered"])

    def test_every_kind_of_cell(self) -> None:
        self.code_runs.cells_by_code[CODE] = lambda run: [
            "=1+1", "x" * 1000, run.trade.price, True, None, "", "+49 30", "007",
        ]
        self.dispatch(self.save(), make_trades(1))
        self.work()
        self.assertEqual(self.file.rows[0], [[
            {"stringValue": "=1+1"}, {"stringValue": "x" * 1000}, {"numberValue": TRADE_PRICE},
            {"boolValue": True}, {}, {}, {"stringValue": "+49 30"},
            {"stringValue": "007"},
        ]])

    def test_replay_adds_the_rows_again(self) -> None:
        record = self.save()
        self.dispatch(record, make_trades(1))
        self.dispatch(record, make_trades(1), send_kind="replay")
        self.work()
        self.assertEqual(self.rows(), ["ORD1", "ORD1"])

    def test_preliminary_fills_and_errors_alone_add_nothing(self) -> None:
        record = self.save()
        self.dispatch(record, make_trades(1), send_kind="preliminary")
        self.dispatch(record, [], errors=["ZZ-ERROR-MESSAGE"])
        self.work()
        self.assertEqual((self.file.rows, self.google.calls), ({}, {}))

    def test_trades_with_errors_add_the_trades(self) -> None:
        self.dispatch(self.save(), make_trades(1), errors=["ZZ-ERROR-MESSAGE"])
        self.work()
        self.assertEqual(self.rows(), ["ORD1"])

    def test_debug_inbox_gets_everything_and_google_nothing(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "inbox"}), \
             unittest.mock.patch(
                 "relay_core.notifier.google_sheet.debug_rows.httpx.post",
                 return_value=httpx.Response(200),
             ) as post:
            record = self.save()
            self.dispatch(record, make_trades(2))
            self.work()
            self.dispatch(self.save("s0", keep_unsent_days=0), make_trades(1))
        self.assertEqual(
            [len(call.kwargs["json"]["rows"]) for call in post.call_args_list], [2, 1],
        )
        self.assertEqual((self.file.rows, self.google.calls), ({}, {}))
        # They count towards no limit either.
        self.assertEqual(self.count_rows("trade_queue_row_counts"), 0)

    def test_made_up_trade_queued_for_the_debug_inbox_never_reaches_the_sheet(self) -> None:
        record = self.save()
        with unittest.mock.patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "inbox"}):
            self.dispatch(record, make_trades(2))
        self.work()
        self.assertEqual((self.states(), self.file.rows), (["failed"], {}))


class TestTradesThatWait(_SheetNotifierTestCase):
    """The notifier, its account or its code change while trades wait for it."""

    def setUp(self) -> None:
        super().setUp()
        self.record = self.save()

    def test_new_code_applies_to_what_waits(self) -> None:
        self.code_runs.errors = [UserCodeError("ZZ-ERROR-MESSAGE", 1, "crashed")]
        self.code_runs.cells_by_code[_WARM] = lambda run: [f"new {run.trade.orderId}"]
        self.dispatch(self.record, make_trades(2))
        self.work()
        self.assertEqual(self.states(), ["waiting"])
        self.assertEqual(self.saved_error(), "ZZ-ERROR-MESSAGE")
        self.save(code=_WARM)
        self.work()
        self.assertEqual(self.rows(), ["new ORD1", "new ORD2"])
        self.assertIsNone(self.saved_error())

    def test_error_of_the_code_is_saved_only_if_its_owner_wants_it(self) -> None:
        for keep_unsent_days, saves in ((7, True), (7, False), (0, True), (0, False)):
            with self.subTest(days=keep_unsent_days, saves=saves):
                record = self.save(
                    f"s-{keep_unsent_days}-{saves}", keep_unsent_days=keep_unsent_days,
                    save_last_code_error=saves,
                )
                self.code_runs.errors = [UserCodeError("ZZ-ERROR-MESSAGE", 1, "crashed")]
                with contextlib.suppress(NotificationError):
                    self.dispatch(record, make_trades(1))
                self.work()
                self.assertEqual(
                    self.saved_error(record.id), "ZZ-ERROR-MESSAGE" if saves else None,
                )
                with connect() as conn:
                    # Nowhere else either.
                    self.assertEqual(conn.execute(
                        "SELECT last_error, error_detail FROM deliveries WHERE notifier_id = ?",
                        (record.id,),
                    ).fetchall(), [("The code crashed", None)])

    def test_access_that_ended_keeps_them_and_they_are_written_after_a_reconnect(self) -> None:
        self.google.end_access(self.account)
        self.start_relay()
        self.dispatch(self.record, make_trades(2))
        self.work()
        self.assertEqual((self.states(), self.google.calls["append"]), (["waiting"], 0))
        self.assertEqual(
            self.email_subjects(), ["[relayport] The access to a Google account ended"],
        )
        result = self.reconnect()
        self.assertEqual(result.fileProblems, [])
        # At once: no wait for the next try on schedule.
        self.work()
        self.assertEqual((self.rows(), self.states()), (_order_ids(2), ["delivered"]))

    def test_choosing_any_file_with_the_account_repairs_it_too(self) -> None:
        self.google.end_access(self.account)
        self.start_relay()
        self.dispatch(self.record, make_trades(2))
        self.work()
        self.choose_file()
        self.work()
        self.assertEqual(self.rows(), _order_ids(2))

    def test_file_lost_with_the_access_is_named_and_its_trades_wait_for_it(self) -> None:
        self.google.end_access(self.account)
        self.account.picked.clear()
        self.start_relay()
        self.dispatch(self.record, make_trades(2))
        self.work()
        (problem,) = self.reconnect().fileProblems
        self.assertEqual((problem.notifierId, problem.wasChecked), ("s1", True))
        self.work()
        self.assertEqual(self.states(), ["waiting"])
        # What is wrong now is another matter than the access.
        self.assertEqual(len(self.emails), 2)
        self.account.picked.add(_FILE)
        self.save()
        self.work()
        self.assertEqual(self.rows(), _order_ids(2))

    def test_access_that_ends_during_a_direct_send_is_emailed_once(self) -> None:
        self.google.end_access(self.account)
        self.start_relay()
        record = self.save("s0", keep_unsent_days=0)
        for _ in range(2):
            with self.assertRaises(NotificationError):
                self.dispatch(record, make_trades(1))
        self.assertEqual(
            self.email_subjects(), ["[relayport] The access to a Google account ended"],
        )

    def test_account_that_is_disconnected_keeps_them_until_the_sheet_is_chosen_again(self) -> None:
        self.connections.disconnect(OWNER, self.connection_id)
        self.dispatch(self.record, make_trades(2))
        self.work()
        self.assertEqual(self.states(), ["waiting"])
        self.save(connection_id=self.connect_account())
        self.work()
        self.assertEqual(self.rows(), _order_ids(2))

    def test_google_not_set_up_keeps_them_until_it_is(self) -> None:
        """The relay starts and runs, and the host is told."""
        self.start_relay(client=None)
        self.dispatch(self.record, make_trades(2))
        self.work()
        self.assertEqual(self.states(), ["waiting"])
        self.assertIn("Google is not set up", self.email_subjects()[0])
        self.start_relay()
        self.clock.advance(60)
        self.work()
        self.assertEqual(self.rows(), _order_ids(2))

    def test_sandbox_that_is_down_keeps_them_and_google_is_not_asked(self) -> None:
        self.code_runs.errors = [SandboxUnreachableError("ZZ-ERROR-MESSAGE")]
        self.dispatch(self.record, make_trades(2))
        self.work()
        self.assertEqual((self.states(), self.google.calls), (["waiting"], {}))
        self.assertIn("sandbox is not running", self.email_subjects()[0])
        self.clock.advance(60)
        self.work()
        self.assertEqual(self.rows(), _order_ids(2))

    def test_file_in_the_bin_is_written_to_once_it_is_restored(self) -> None:
        self.file.trashed = True
        self.dispatch(self.record, make_trades(2))
        self.work()
        self.assertEqual((self.states(), self.google.calls["append"]), (["waiting"], 0))
        self.file.trashed = False
        self.save()
        self.work()
        self.assertEqual(self.rows(), _order_ids(2))

    def test_client_google_refuses_is_emailed_to_the_host_once(self) -> None:
        self.google.answer("refresh", httpx.Response(401, json={"error": "invalid_client"}))
        self.start_relay()
        self.dispatch(self.record, make_trades(1))
        self.work()
        self.assertEqual(self.states(), ["waiting"])
        self.assertEqual(len(self.emails), 1)

    def test_token_that_ends_before_the_write_is_replaced_at_once(self) -> None:
        def end_tokens() -> None:
            self.google.before.clear()
            self.google.access_tokens.clear()

        self.google.before["append"] = end_tokens
        self.dispatch(self.record, make_trades(2))
        self.work()
        self.assertEqual((self.rows(), self.google.calls["append"]), (_order_ids(2), 2))
        self.assertEqual(self.emails, [])


class TestRenamedAtGoogle(_SheetNotifierTestCase):
    def _stored_names(self) -> tuple[str, str]:
        with connect_console_db() as conn:
            row = OwnedNotifiers(conn, OWNER).get_notifier("s1")
        if row is None:
            raise AssertionError("The notifier is gone")
        settings = google_sheet_record_from_row(row).settings
        return settings.fileName, settings.sheetName

    def test_write_stores_what_google_now_calls_the_file_and_the_sheet(self) -> None:
        record = self.save()
        self.assertEqual(self._stored_names(), (FILE_NAME, SHEET_NAME))
        self.file.name = "ZZ-RENAMED-FILE"
        self.file.sheets = [
            {"properties": {"sheetId": 0, "title": "ZZ-RENAMED-SHEET", "sheetType": "GRID"}},
        ]
        self.dispatch(record, make_trades(2))
        self.work()
        self.assertEqual(self.rows(), _order_ids(2))
        self.assertEqual(self._stored_names(), ("ZZ-RENAMED-FILE", "ZZ-RENAMED-SHEET"))
        said = [line for line in self.log_lines if "new name" in line]
        self.assertEqual(len(said), 1, said)
        self.assertNotIn("ZZ-", said[0])

    def test_names_of_a_sheet_chosen_meanwhile_are_left_alone(self) -> None:
        record = self.save()
        self.file.sheets = [
            {"properties": {"sheetId": 0, "title": "ZZ-RENAMED-SHEET", "sheetType": "GRID"}},
            {"properties": {"sheetId": 7, "title": "Another", "sheetType": "GRID"}},
        ]

        def choose_the_other_sheet() -> None:
            self.google.after.pop("append")
            self.save(sheet_id=7)

        self.google.after["append"] = choose_the_other_sheet
        self.dispatch(record, make_trades(1))
        self.work()
        self.assertEqual(self._stored_names(), (FILE_NAME, SHEET_NAME))


class TestStopsAndLostAnswers(_SheetNotifierTestCase):
    def _lose_answers(self) -> None:
        def lose() -> None:
            raise httpx.ReadTimeout("ZZ-ERROR-MESSAGE")

        self.google.after["append"] = lose

    def test_queue_stopped_halfway(self) -> None:
        self.dispatch(self.save(), make_trades(60))
        self.worker.work_once()
        self.start_relay()
        self.work()
        self.assertEqual(self.rows(), _order_ids(60))

    def test_queue_gives_up_after_three_lost_answers(self) -> None:
        self._lose_answers()
        self.dispatch(self.save(), make_trades(2))
        for _ in range(5):
            self.work()
            self.clock.advance(DAY_S // 4)
        # The rows are there three times, never more, and the owner is told.
        self.assertEqual(self.rows(), _order_ids(2) * 3)
        self.assertEqual(self.states(), ["failed"])

    def test_some_minutes_of_503_to_the_write_lose_no_trade(self) -> None:
        # The file and the sheet can be read all along: only the write fails.
        self.google.answer("append", sheets_error(503, "UNAVAILABLE"))
        self.dispatch(self.save(), make_trades(2))
        outage_ends_at = self.clock.now + 7 * 60
        while self.clock.now < outage_ends_at:
            self.work()
            self.clock.advance(30)
        del self.google.before["append"]
        for _ in range(8):
            self.work()
            self.clock.advance(15 * 60)
        self.assertEqual((self.states(), self.rows()), (["delivered"], _order_ids(2)))

    def test_direct_send_stopped_halfway(self) -> None:
        record = self.save(keep_unsent_days=0)
        appended = {"count": 0}

        def refuse_the_second() -> httpx.Response | None:
            appended["count"] += 1
            return sheets_error(500, "INTERNAL") if appended["count"] == 2 else None

        self.google.before["append"] = refuse_the_second
        with self.assertRaises(NotificationError):
            self.dispatch(record, make_trades(60))
        self.assertEqual(self.rows(), _order_ids(25))
        self.dispatch(record, make_trades(60))
        self.assertEqual(self.rows(), _order_ids(60))
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)

    def test_direct_send_gives_up_after_three_lost_answers(self) -> None:
        record = self.save(keep_unsent_days=0)
        self._lose_answers()
        for _ in range(2):
            with self.assertRaises(NotificationError):
                self.dispatch(record, make_trades(2))
        # Does not raise: the engine marks the fills.
        self.dispatch(record, make_trades(2))
        self.dispatch(record, make_trades(2))
        self.assertEqual(self.rows(), _order_ids(2) * 3)


class TestSharedFile(_SheetNotifierTestCase):
    def test_two_notifiers_and_two_users_with_one_file(self) -> None:
        mine = self.save("s1")
        also_mine = self.save("s2", code=_WARM)
        self.code_runs.cells_by_code[_WARM] = lambda run: [f"b {run.trade.orderId}"]
        theirs = self.save(
            "s3", owner_id=OTHER_OWNER, connection_id=self.connect_account(OTHER_OWNER),
        )
        for record in (mine, also_mine, theirs):
            self.dispatch(record, make_trades(30))
        self.work()
        rows = self.rows()
        self.assertEqual(sorted(map(str, rows)), sorted(map(str, (
            *_order_ids(30), *_order_ids(30), *(f"b ORD{number}" for number in range(1, 31)),
        ))))

    def test_never_two_writes_at_once(self) -> None:
        """Four threads write, for two users."""
        running = {"now": 0, "most": 0}
        all_written = threading.Event()

        def enter() -> None:
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])
            # A write takes a moment, so that a second one that is let in
            # begins during it. Nothing else would show two at once.
            time.sleep(0.02)

        def leave() -> None:
            running["now"] -= 1
            if len(self.file.rows[0]) >= 120:
                all_written.set()

        self.google.before["append"], self.google.after["append"] = enter, leave
        theirs = self.connect_account(OTHER_OWNER)
        self.dispatch(self.save("s1"), make_trades(60))
        self.dispatch(self.save("s3", owner_id=OTHER_OWNER, connection_id=theirs), make_trades(60))
        self.worker.start()
        all_written.wait(10)
        self.assertTrue(self.worker.stop(5))
        self.assertEqual((len(self.file.rows[0]), running["most"]), (120, 1))

    def test_connection_of_another_user_writes_nothing(self) -> None:
        """No save allows it. A stored one would still find no account."""
        self.dispatch(self.save("s3", owner_id=OTHER_OWNER), make_trades(1))
        self.work()
        self.assertEqual((self.file.rows, self.google.calls), ({}, {}))


class TestNothingPrivateIsSaid(_SheetNotifierTestCase):
    def setUp(self) -> None:
        for name in ("httpx", "httpcore"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
        # What a start with the web console on does.
        hide_request_urls_in_logs()
        super().setUp()

    def test_no_log_line_or_email_holds_any_of_it(self) -> None:
        record = self.save()
        self.code_runs.errors = [
            UserCodeError("ZZ-ERROR-MESSAGE", 1, "crashed"),
            SandboxUnreachableError("ZZ-ERROR-MESSAGE"),
        ]
        causes = ("code", "sandbox", "bin", "sheet", "rows", "answer", "network", "access")
        for number, cause in enumerate(causes, start=1):
            if cause == "bin":
                self.file.trashed = True
            elif cause == "sheet":
                self.file.trashed, self.file.sheets = False, []
            elif cause == "rows":
                self.google.answer("append", sheets_error(400, "INVALID_ARGUMENT"))
            elif cause == "answer":
                self.google.answer("append", httpx.ReadTimeout("ZZ-ERROR-MESSAGE"))
            elif cause == "network":
                self.google.answer("file", httpx.ConnectError("ZZ-ERROR-MESSAGE"))
            elif cause == "access":
                self.google.before.clear()
                self.google.end_access(self.account)
            self.dispatch(record, [make_trade(number)])
            self.work()
            self.save()
            self.work()
        zero_days = self.save("s0", keep_unsent_days=0)
        with self.assertRaises(NotificationError):
            self.dispatch(zero_days, [make_trade(99)])
        self.clock.advance(8 * DAY_S)
        self.make_upkeep().run_once()
        said = self.log_lines + [text for email in self.emails for text in email]
        self.assertGreater(len(self.emails), 2)
        self.assertGreater(len(said), 20)
        private = (
            *SECRET_TEXTS, CODE, "ZZ-CODE", CELL, FILE_NAME, SHEET_NAME, _FILE, _EMAIL,
            CLIENT.client_secret, *self.google.issued_secrets,
        )
        for text in said:
            for secret in private:
                self.assertNotIn(secret, text)


class TestWaitForTheFile(_SheetNotifierTestCase):
    def test_part_that_finds_the_file_in_use_waits_without_a_failure(self) -> None:
        self.dispatch(self.save(), make_trades(1))
        access = GoogleSheetAccess(self.connections)
        register_sheet_access(access)
        access._turns.take(_FILE, wait_limit_s=0)
        with unittest.mock.patch.object(sheet_access, "_FILE_TURN_WAIT_S", 0.0):
            self.work()
        self.assertEqual((self.states(), self.emails), (["waiting"], []))
        access._turns.give_back(_FILE, has_written=False)
        self.clock.advance(5)
        self.work()
        self.assertEqual(self.rows(), ["ORD1"])


class TestLimits(_SheetNotifierTestCase):
    """From a dispatch to Google, with the clock of the worker for the limits."""

    def _dispatch_each_alone(self, record: GoogleSheetRecord, trades: Sequence[Trade]) -> None:
        for trade in trades:
            self.dispatch(record, [trade])

    def test_no_trade_is_lost_or_written_twice(self) -> None:
        count = 2 * MAX_WRITES_PER_ACCOUNT + 7
        self._dispatch_each_alone(self.save(), make_trades(count))
        for minute in range(3):
            self.work()
            runs, requests = len(self.code_runs.runs), self.google.calls.total()
            # Nothing more is run or asked for until the minute is over.
            self.clock.advance(59)
            self.work()
            self.assertEqual(
                (len(self.code_runs.runs), self.google.calls.total()), (runs, requests),
            )
            self.assertEqual(
                self.google.calls["append"], min((minute + 1) * MAX_WRITES_PER_ACCOUNT, count),
            )
            self.clock.advance(1)
        self.assertEqual(self.rows(), _order_ids(count))
        self.assertEqual((set(self.states()), self.emails), ({"delivered"}, []))

    def test_busy_user_leaves_the_other_users_of_the_google_account_their_writes(self) -> None:
        users_record = self.save(
            "s2", owner_id=OTHER_OWNER, connection_id=self.connect_account(OTHER_OWNER),
        )
        busy_record = self.save()
        self._dispatch_each_alone(busy_record, make_trades(80))
        self.work()
        shared = MAX_WRITES_PER_ACCOUNT - GUARANTEED_WRITES_PER_OWNER
        self.assertEqual(self.google.calls["append"], shared)
        self._dispatch_each_alone(users_record, make_trades(9, first=900))
        self.work()
        self.assertEqual(
            self.rows()[shared:], _order_ids(GUARANTEED_WRITES_PER_OWNER, first=900),
        )

    def test_refusal_of_google_is_a_wait_of_a_minute(self) -> None:
        self.dispatch(self.save(), make_trades(30))
        self.google.answer("append", sheets_error(429, "RESOURCE_EXHAUSTED"))
        self.work()
        self.assertEqual((self.states(), self.rows()), (["waiting"], []))
        self.assertEqual(
            self.email_subjects(), ["[relayport] Google refuses requests: too many in a minute"],
        )
        self.google.before.clear()
        self.clock.advance(60)
        self.work()
        self.assertEqual((self.rows(), self.states()), (_order_ids(30), ["delivered"]))

    def test_direct_sends_stop_at_the_limit_and_go_on_with_the_next_poll(self) -> None:
        record = self.save(keep_unsent_days=0)
        for number in range(1, MAX_WRITES_PER_ACCOUNT + 1):
            self.dispatch(record, [make_trade(number)])
        runs = len(self.code_runs.runs)
        late = make_trade(MAX_WRITES_PER_ACCOUNT + 1)
        with self.assertRaises(NotificationError):
            self.dispatch(record, [late])
        self.assertEqual((len(self.code_runs.runs), self.emails), (runs, []))
        self.clock.advance(60)
        self.dispatch(record, [late])
        self.assertEqual(self.rows(), _order_ids(MAX_WRITES_PER_ACCOUNT + 1))

    def test_many_threads_never_pass_the_limit(self) -> None:
        for owner_id in (OWNER, OTHER_OWNER):
            connection_id = (
                self.connection_id if owner_id == OWNER else self.connect_account(OTHER_OWNER)
            )
            record = self.save(f"of-{owner_id[0]}", owner_id=owner_id, connection_id=connection_id)
            self._dispatch_each_alone(record, make_trades(45))
        threads = [threading.Thread(target=self.work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.google.calls["append"], MAX_WRITES_PER_ACCOUNT)


# The tests of the imported base class run in its own module.
del QueueTestCase
