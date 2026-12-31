"""Unit tests for the rules of a connected Google account."""

import logging
import threading
import unittest.mock
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TypeVar

import httpx

from integrations.google.connections import (
    MAX_CONNECTIONS_PER_OWNER,
    GoogleConnections,
    SignInCode,
)
from integrations.google.drive import SpreadsheetList
from integrations.google.errors import (
    ConnectionEndedError,
    ConnectionNotFoundError,
    FileRefusedError,
    GoogleClientRefusedError,
    GoogleNotConfiguredError,
    GoogleTooManyRequestsError,
    GoogleUnavailableError,
    GrantRefusedError,
    ScopeNotGrantedError,
    SignInOverlapsDisconnectError,
    WrongAccountError,
)
from integrations.google.request_limits import MAX_OTHER_READS_PER_ACCOUNT, RequestLimitError
from integrations.google.settings import GoogleClient
from integrations.google.test_support import (
    CLIENT,
    RETURN_ADDRESS,
    FakeAccount,
    FakeGoogleTestCase,
    drive_error,
    sheets_error,
)
from integrations.google.time_limit import TimeLimit
from relay_core.console_db.connection import connect
from relay_core.console_db.google_connections import (
    GoogleConnectionRow,
    OwnedGoogleConnections,
    TooManyGoogleConnectionsError,
)
from relay_core.console_db.notifiers import OwnedNotifiers, StoreCorruptError
from relay_core.console_db.test_support import (
    ADMIN_ID,
    ADMIN_OWNER_ID,
    USER_ID,
    USER_OWNER_ID,
    StoreTestCase,
    insert_user,
)
from relay_core.notifier.google_sheet.record import GoogleSheetRecord
from relay_core.notifier.google_sheet.test_support import FILE_NAME, SHEET_NAME, make_record
from relay_core.notifier.records import row_from_record
from relay_core.owner_id import OwnerId

_FILE = "file-id-0123456789"
_VERIFIER = "verifier"

_ResultT = TypeVar("_ResultT")


class GoogleConnectionsTestCase(FakeGoogleTestCase, StoreTestCase):
    """Two users, a Google account with a spreadsheet, and clocks that stand still."""

    def setUp(self) -> None:
        super().setUp()
        patcher = unittest.mock.patch.dict("os.environ", {"CONSOLE_DB_PATH": self.db_path})
        patcher.start()
        self.addCleanup(patcher.stop)
        # Every email, to the host and to an owner.
        self.send_alert = unittest.mock.MagicMock(return_value="sent")
        for target in (
            "integrations.google.connections.send_alert",
            "relay_core.deliveries.trade_queue.alerts.send_alert",
        ):
            alert_patcher = unittest.mock.patch(target, self.send_alert)
            alert_patcher.start()
            self.addCleanup(alert_patcher.stop)
        with connect() as conn:
            insert_user(conn, ADMIN_ID, sign_in_name="admin", is_admin=True)
            insert_user(conn, USER_ID)
        self.now = 1000.0
        self.monotonic_now = 50.0
        self.connections = self.make_connections(CLIENT)
        self.account = self.add_google_account("person@example.com")

    def make_connections(self, client: GoogleClient | None) -> GoogleConnections:
        return GoogleConnections(
            client, clock=lambda: self.now, monotonic=lambda: self.monotonic_now,
        )

    def add_google_account(self, email: str) -> FakeAccount:
        account = self.google.add_account(email)
        account.add_file(_FILE)
        account.picked.add(_FILE)
        return account

    def sign_in_code(self, account: FakeAccount, *, began_at: float = 60.0) -> SignInCode:
        return SignInCode(
            code=self.google.issue_code_for_verifier(account, _VERIFIER), verifier=_VERIFIER,
            return_address=RETURN_ADDRESS, began_at=began_at,
        )

    def connect_account(
        self, owner_id: OwnerId = ADMIN_OWNER_ID, account: FakeAccount | None = None,
    ) -> str:
        row, _ = self.connections.connect_account(
            owner_id, self.sign_in_code(account or self.account), file_id=_FILE,
        )
        return row.id

    def store_notifier(self, record: GoogleSheetRecord) -> None:
        with connect() as conn:
            OwnedNotifiers(conn, record.owner_id).insert_notifier(row_from_record(record))

    def stored(self, owner_id: OwnerId = ADMIN_OWNER_ID) -> list[GoogleConnectionRow]:
        return self.connections.list_connections(owner_id)

    def stored_token(self, connection_id: str) -> str:
        with connect() as conn:
            token = OwnedGoogleConnections(conn, ADMIN_OWNER_ID).get_refresh_token(connection_id)
        if token is None:
            raise AssertionError("no such connection")
        return token.value


class TestConnectAccount(GoogleConnectionsTestCase):
    def test_stores_the_account_and_returns_the_checked_file(self) -> None:
        row, spreadsheet = self.connections.connect_account(
            ADMIN_OWNER_ID, self.sign_in_code(self.account), file_id=_FILE,
        )
        self.assertEqual((row.email, spreadsheet.name), ("person@example.com", "Trades 2026"))
        self.assertEqual(self.stored(), [row])
        self.assertIn(self.stored_token(row.id), self.google.refresh_tokens)

    def test_nothing_is_stored_and_nothing_revoked_when_it_is_refused(self) -> None:
        # A revocation would end the access of others with the same account.
        other = self.add_google_account("other@example.com")
        self.connect_account(USER_OWNER_ID, other)
        unticked = SignInCode(
            code=self.google.issue_code_for_verifier(other, _VERIFIER, scope=""),
            verifier=_VERIFIER, return_address=RETURN_ADDRESS, began_at=60.0,
        )
        with self.assertRaises(ScopeNotGrantedError):
            self.connections.connect_account(ADMIN_OWNER_ID, unticked, file_id=_FILE)
        with self.assertRaises(FileRefusedError):
            self.connections.connect_account(
                ADMIN_OWNER_ID, self.sign_in_code(other), file_id="never-picked-file",
            )
        used = self.sign_in_code(other)
        self.connections.connect_account(USER_OWNER_ID, used, file_id=_FILE)
        with self.assertRaises(GrantRefusedError):
            self.connections.connect_account(ADMIN_OWNER_ID, used, file_id=_FILE)
        for endpoint in ("about", "file"):
            self.google.answer(endpoint, httpx.ReadTimeout("slow"))
            with self.assertRaises(GoogleUnavailableError):
                self.connections.connect_account(
                    ADMIN_OWNER_ID, self.sign_in_code(other), file_id=_FILE,
                )
            del self.google.before[endpoint]
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.google.calls["revoke"], 0)

    def test_a_new_token_google_refuses_is_googles_problem(self) -> None:
        self.google.answer("about", drive_error(401, "authError"))
        with self.assertRaises(GoogleUnavailableError):
            self.connect_account()

    def test_same_account_again_replaces_the_token_without_revoking_the_old_one(self) -> None:
        first = self.connect_account()
        old_token = self.stored_token(first)
        self.assertEqual(self.connect_account(), first)
        self.assertNotEqual(self.stored_token(first), old_token)
        self.assertEqual(self.google.calls["revoke"], 0)

    def test_one_account_too_many(self) -> None:
        for number in range(MAX_CONNECTIONS_PER_OWNER):
            self.connect_account(account=self.add_google_account(f"{number}@example.com"))
        with self.assertRaises(TooManyGoogleConnectionsError):
            self.connect_account()
        self.assertEqual(self.google.calls["revoke"], 0)
        self.assertEqual(len(self.stored()), MAX_CONNECTIONS_PER_OWNER)

    def test_without_a_client(self) -> None:
        connections = self.make_connections(None)
        with self.assertRaises(GoogleNotConfiguredError):
            connections.connect_account(
                ADMIN_OWNER_ID, self.sign_in_code(self.account), file_id=_FILE,
            )
        self.assertEqual(self.google.calls.total(), 0)


class TestReconnectAccount(GoogleConnectionsTestCase):
    def test_same_account_repairs_the_connection(self) -> None:
        connection_id = self.connect_account()
        self.google.end_access(self.account)
        with self.assertRaises(ConnectionEndedError):
            self.connections.get_access_token(
                ADMIN_OWNER_ID, connection_id, refused=self._kept_token(connection_id),
            )
        self.assertIsNotNone(self.stored()[0].ended_at)
        row = self.connections.reconnect_account(
            ADMIN_OWNER_ID, self.sign_in_code(self.account), connection_id=connection_id,
        )
        self.assertEqual((row.id, row.ended_at), (connection_id, None))
        self.connections.get_access_token(ADMIN_OWNER_ID, connection_id)

    def _kept_token(self, connection_id: str) -> str:
        return self.connections._access_tokens[ADMIN_OWNER_ID, connection_id].value

    def test_another_account_is_refused_and_changes_nothing(self) -> None:
        connection_id = self.connect_account()
        before = self.stored_token(connection_id)
        # The same address, now of another account: the email proves nothing.
        other = FakeAccount(self.account.email, "another-permission-id")
        with self.assertRaises(WrongAccountError):
            self.connections.reconnect_account(
                ADMIN_OWNER_ID, self.sign_in_code(other), connection_id=connection_id,
            )
        self.assertEqual(self.stored_token(connection_id), before)
        self.assertEqual(self.google.calls["revoke"], 0)

    def test_connection_of_another_user_is_not_found(self) -> None:
        connection_id = self.connect_account()
        before = self.stored_token(connection_id)
        with self.assertRaises(ConnectionNotFoundError):
            self.connections.reconnect_account(
                USER_OWNER_ID, self.sign_in_code(self.account), connection_id=connection_id,
            )
        self.assertEqual(self.stored_token(connection_id), before)
        self.assertEqual(self.stored(USER_OWNER_ID), [])


class TestGetAccessToken(GoogleConnectionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.connection_id = self.connect_account()

    def _get(self, refused: str | None = None) -> str:
        return self.connections.get_access_token(
            ADMIN_OWNER_ID, self.connection_id, refused=refused,
        )

    def test_kept_until_shortly_before_it_expires(self) -> None:
        first = self._get()
        self.monotonic_now += 3599 - 301
        self.assertEqual(self._get(), first)
        self.assertEqual(self.google.calls["refresh"], 0)
        self.monotonic_now += 2
        self.now = 2000.0
        self.assertNotEqual(self._get(), first)
        self.assertEqual(self.google.calls["refresh"], 1)
        self.assertEqual(self.stored()[0].refreshed_at, 2000)

    def test_refused_token_is_replaced(self) -> None:
        first = self._get()
        self.assertNotEqual(self._get(refused=first), first)

    def test_connection_of_another_user_is_not_found(self) -> None:
        with self.assertRaises(ConnectionNotFoundError):
            self.connections.get_access_token(USER_OWNER_ID, self.connection_id)

    def test_invalid_grant_ends_the_connection(self) -> None:
        first = self._get()
        self.google.end_access(self.account)
        self.now = 3000.0
        with self.assertRaises(ConnectionEndedError):
            self._get(refused=first)
        self.assertEqual(self.stored()[0].ended_at, 3000)
        # From then on Google is not asked, and no kept token is used.
        calls = self.google.calls["refresh"]
        with self.assertRaises(ConnectionEndedError):
            self._get()
        self.assertEqual(self.google.calls["refresh"], calls)

    def test_kept_token_is_not_used_once_another_process_saw_the_end(self) -> None:
        self._get()
        with connect() as conn:
            store = OwnedGoogleConnections(conn, ADMIN_OWNER_ID)
            token = store.get_refresh_token(self.connection_id)
            assert token is not None
            store.record_ended(self.connection_id, token, now=1500)
        with self.assertRaises(ConnectionEndedError):
            self._get()

    def test_temporary_failures_do_not_end_it(self) -> None:
        first = self._get()
        for answer in (
            httpx.Response(500, json={"error": "internal_failure"}),
            httpx.Response(503), httpx.Response(429),
            httpx.ReadTimeout("slow"), httpx.ConnectError("down"),
        ):
            self.google.answer("refresh", answer)
            with self.subTest(answer=repr(answer)), self.assertRaises(GoogleUnavailableError):
                self._get(refused=first)
            self.assertIsNone(self.stored()[0].ended_at)
        self.send_alert.assert_not_called()
        del self.google.before["refresh"]
        self._get(refused=first)

    def test_refused_client_alerts_the_host_and_does_not_end_it(self) -> None:
        first = self._get()
        self.google.answer("refresh", httpx.Response(401, json={
            "error": "invalid_client", "error_description": "secret detail",
        }))
        with self.assertRaises(GoogleClientRefusedError):
            self._get(refused=first)
        self.assertIsNone(self.stored()[0].ended_at)
        self.send_alert.assert_called_once()
        self.assertIn("HTTP 401 invalid_client", self.send_alert.call_args.kwargs["body"])
        self.assertNotIn("secret detail", str(self.send_alert.call_args))

    def test_host_is_told_while_no_lock_is_held(self) -> None:
        """The email can take seconds."""
        held: list[int] = []
        self.send_alert.side_effect = lambda **_: held.append(len(self.connections._locks._locks))
        self.google.answer("refresh", httpx.Response(401, json={"error": "invalid_client"}))
        with self.assertRaises(GoogleClientRefusedError):
            self._get(refused=self._get())
        self.assertEqual(held, [0])


class TestEmailWhenAccessEnds(GoogleConnectionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.connection_id = self.connect_account()

    def _use(self, owner_id: OwnerId = ADMIN_OWNER_ID, connection_id: str = "") -> None:
        """Ask for a new token once Google has ended the access."""
        connection_id = connection_id or self.connection_id
        self.connections._access_tokens.clear()
        with self.assertRaises(ConnectionEndedError):
            self.connections.get_access_token(owner_id, connection_id)

    def _reconnect(self) -> None:
        self.connections.reconnect_account(
            ADMIN_OWNER_ID, self.sign_in_code(self.account), connection_id=self.connection_id,
        )

    def test_owner_gets_one_that_names_the_notifiers(self) -> None:
        self.store_notifier(make_record(
            "s1", owner_id=ADMIN_OWNER_ID, connection_id=self.connection_id,
        ))
        self.store_notifier(make_record(
            "s2", owner_id=ADMIN_OWNER_ID, connection_id="another-connection",
        ))
        self.google.end_access(self.account)
        self._use()
        self._use()
        self.send_alert.assert_called_once()
        body = self.send_alert.call_args.kwargs["body"]
        self.assertIn("Notifier s1 (s1)", body)
        self.assertNotIn("s2", body)
        for private in (
            self.account.email, _FILE, FILE_NAME, SHEET_NAME, *self.google.issued_secrets,
        ):
            self.assertNotIn(private, str(self.send_alert.call_args))

    def test_each_time_it_ends_again(self) -> None:
        self.google.end_access(self.account)
        self._use()
        self._reconnect()
        self.google.end_access(self.account)
        self._use()
        self.assertEqual(self.send_alert.call_count, 2)

    def test_sent_while_no_lock_is_held(self) -> None:
        held: list[int] = []

        def send(**_: str) -> str:
            held.append(len(self.connections._locks._locks))
            return "sent"

        self.send_alert.side_effect = send
        self.google.end_access(self.account)
        self._use()
        self.assertEqual(held, [0])

    def test_of_a_user_without_an_address_is_logged_and_not_sent(self) -> None:
        """Never to the host's mailbox, which another person reads."""
        connection_id = self.connect_account(USER_OWNER_ID)
        self.google.end_access(self.account)
        with self.assertLogs("deliveries.trade_queue", logging.WARNING):
            self._use(USER_OWNER_ID, connection_id)
        # And not again every hour.
        with self.assertNoLogs("deliveries.trade_queue", logging.WARNING):
            self.connections.tell_owners_of_untold_endings()
        self.send_alert.assert_not_called()

    def test_that_could_not_be_sent_is_sent_later(self) -> None:
        for result in ("failed", "suppressed"):
            with self.subTest(result):
                self.send_alert.reset_mock()
                self.send_alert.return_value = result
                self.google.end_access(self.account)
                self._use()
                self.connections.tell_owners_of_untold_endings()
                self.assertEqual(self.send_alert.call_count, 2)
                self.send_alert.return_value = "sent"
                self.connections.tell_owners_of_untold_endings()
                self.connections.tell_owners_of_untold_endings()
                self.assertEqual(self.send_alert.call_count, 3)
                self._reconnect()

    def test_that_is_no_longer_true_is_dropped(self) -> None:
        for repair in (
            self._reconnect,
            lambda: self.connections.disconnect(ADMIN_OWNER_ID, self.connection_id),
        ):
            self.send_alert.return_value = "failed"
            self.google.end_access(self.account)
            self._use()
            repair()
            self.send_alert.reset_mock()
            self.connections.tell_owners_of_untold_endings()
            self.connections.tell_owners_of_untold_endings()
            self.send_alert.assert_not_called()

    def test_notifiers_that_cannot_be_read_do_not_stop_it(self) -> None:
        self.google.end_access(self.account)
        with unittest.mock.patch(
            "integrations.google.connections.list_notifiers_of_connection",
            side_effect=StoreCorruptError("ZZ-TEXT"),
        ), self.assertLogs("google.connections", logging.ERROR) as logs:
            self._use()
        self.send_alert.assert_called_once()
        self.assertNotIn("ZZ-TEXT", f"{logs.output}{self.send_alert.call_args}")


class TestCheckFiles(GoogleConnectionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.connection_id = self.connect_account()
        self.file_ids = [_FILE]
        for number in range(2):
            file_id = f"file-id-000000000{number}"
            self.account.add_file(file_id)
            self.account.picked.add(file_id)
            self.file_ids.append(file_id)
        self.google.calls.clear()

    def _check(self) -> dict[str, str | None]:
        return self.connections.check_files(ADMIN_OWNER_ID, self.connection_id, self.file_ids)

    def test_says_why_a_file_is_refused_and_goes_on(self) -> None:
        self.account.picked.discard(self.file_ids[1])
        checked = self._check()
        self.assertEqual(list(checked), self.file_ids)
        self.assertEqual((checked[self.file_ids[0]], checked[self.file_ids[2]]), (None, None))
        self.assertIn("Choose the file again", checked[self.file_ids[1]] or "")

    def test_stops_when_google_gives_no_usable_answer(self) -> None:
        for answer in (httpx.ReadTimeout("slow"), drive_error(403, "accessNotConfigured")):
            with self.subTest(str(answer)):
                self.google.calls.clear()
                self.google.answer("file", answer)
                self.assertEqual(self._check(), {})
                self.assertEqual(self.google.calls["file"], 1)

    def test_the_time_is_for_all_of_them(self) -> None:
        with unittest.mock.patch("integrations.google.connections._FILE_CHECKS_LIMIT_S", 0.0):
            self.assertEqual(self._check(), {})
        self.assertEqual(self.google.calls["file"], 0)

    def test_connection_of_another_user_is_not_found(self) -> None:
        with self.assertRaises(ConnectionNotFoundError):
            self.connections.check_files(USER_OWNER_ID, self.connection_id, self.file_ids)
        self.assertEqual(self.google.calls.total(), 0)


class TestListFiles(GoogleConnectionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.connection_id = self.connect_account()

    def _list_files(
        self, owner_id: OwnerId = ADMIN_OWNER_ID, limit_s: float | None = None,
    ) -> SpreadsheetList:
        return self.connections.list_files(owner_id, self.connection_id, limit=TimeLimit(limit_s))

    def test_every_page_is_read(self) -> None:
        for number in range(4):
            self.account.add_file(f"more-{number}-0123456789")
        self.account.picked |= set(self.account.files)
        self.google.files_per_page = 2
        listed = self._list_files()
        self.assertEqual([file.id for file in listed.spreadsheets], list(self.account.files))
        self.assertTrue(listed.is_complete)
        self.assertEqual(self.google.calls["files"], 3)

    def test_list_that_does_not_end_is_cut(self) -> None:
        for number in range(9):
            self.account.add_file(f"more-{number}-0123456789")
        self.account.picked |= set(self.account.files)
        self.google.files_per_page = 1
        listed = self._list_files()
        self.assertEqual((len(listed.spreadsheets), listed.is_complete), (5, False))

    def test_file_that_is_on_two_pages_is_listed_once(self) -> None:
        self.account.add_file("more-0123456789")
        self.account.picked |= set(self.account.files)
        self.google.files_per_page = 1
        first_id = next(iter(self.account.files))

        def move_last_file_first() -> None:
            files = self.account.files
            last_id, last_file = files.popitem()
            others = dict(files)
            files.clear()
            files.update({last_id: last_file, **others})

        self.google.after["files"] = move_last_file_first
        listed = self._list_files()
        self.assertEqual([file.id for file in listed.spreadsheets], [first_id])
        self.assertEqual(self.google.calls["files"], 2)

    def test_refused_access_token_is_refreshed_once(self) -> None:
        self.google.access_tokens.clear()
        self.assertEqual(len(self._list_files().spreadsheets), 1)
        self.assertEqual(self.google.calls["refresh"], 1)

    def test_nothing_is_asked_when_the_time_is_up(self) -> None:
        with self.assertRaises(GoogleUnavailableError):
            self._list_files(limit_s=0.0)
        self.assertEqual(self.google.calls["files"], 0)
        # Nor for the access token that comes first.
        self.connections._access_tokens.clear()
        with self.assertRaises(GoogleUnavailableError):
            self._list_files(limit_s=0.0)
        self.assertEqual(self.google.calls["refresh"], 0)

    def test_connection_of_another_user_is_not_found(self) -> None:
        with self.assertRaises(ConnectionNotFoundError):
            self._list_files(USER_OWNER_ID)


class TestGetFileSheets(GoogleConnectionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.connection_id = self.connect_account()

    def _get_titles(self, owner_id: OwnerId = ADMIN_OWNER_ID, file_id: str = _FILE) -> list[str]:
        _, sheets = self.connections.get_file_sheets(owner_id, self.connection_id, file_id)
        return [sheet.title for sheet in sheets]

    def test_sheets(self) -> None:
        self.assertEqual(self._get_titles(), ["Sheet1"])

    def test_file_is_checked_again(self) -> None:
        self.account.files[_FILE].trashed = True
        with self.assertRaises(FileRefusedError):
            self._get_titles()
        self.assertEqual(self.google.calls["sheets"], 0)

    def test_refused_access_token_is_refreshed_once(self) -> None:
        self.google.access_tokens.clear()
        self.assertEqual(self._get_titles(), ["Sheet1"])
        self.assertEqual(self.google.calls["refresh"], 1)

    def test_access_token_refused_twice_is_given_up(self) -> None:
        self.google.answer("file", drive_error(401, "authError"))
        with self.assertRaises(GoogleUnavailableError):
            self._get_titles()
        self.assertEqual((self.google.calls["refresh"], self.google.calls["file"]), (1, 3))
        self.assertIsNone(self.stored()[0].ended_at)

    def test_api_that_is_not_enabled_alerts_the_host_once(self) -> None:
        self.google.answer("file", drive_error(403, "accessNotConfigured"))
        with self.assertRaises(GoogleClientRefusedError):
            self._get_titles()
        self.send_alert.assert_called_once()

    def test_connection_of_another_user_is_not_found(self) -> None:
        with self.assertRaises(ConnectionNotFoundError):
            self._get_titles(USER_OWNER_ID)


class TestTooManyRequestsAtGoogle(GoogleConnectionsTestCase):
    """Google says so itself: the host is told, whichever request met it."""

    def setUp(self) -> None:
        super().setUp()
        self.connection_id = self.connect_account()

    def _get_file_sheets(self) -> None:
        self.connections.get_file_sheets(ADMIN_OWNER_ID, self.connection_id, _FILE)

    def _assert_host_was_told_once(self) -> None:
        self.send_alert.assert_called_once()
        email = self.send_alert.call_args.kwargs
        self.assertEqual(email["key"], "google-too-many-requests")
        for private in ("A message of Google", _FILE, self.account.email, self.connection_id):
            self.assertNotIn(private, email["subject"] + email["body"])
        self.send_alert.reset_mock()

    def test_each_request_that_no_trade_waits_for(self) -> None:
        requests: tuple[tuple[str, str, httpx.Response, Callable[[], object]], ...] = (
            ("the sheets of a file", "sheets", sheets_error(429, "RESOURCE_EXHAUSTED"),
             self._get_file_sheets),
            ("the check of a file", "file", drive_error(403, "rateLimitExceeded"),
             self._get_file_sheets),
            ("the list of files", "files", drive_error(403, "userRateLimitExceeded"),
             lambda: self.connections.list_files(
                 ADMIN_OWNER_ID, self.connection_id, limit=TimeLimit(None),
             )),
            ("the account of a sign-in", "about", drive_error(403, "rateLimitExceeded"),
             self.connect_account),
            ("the account of a reconnection", "about", drive_error(403, "rateLimitExceeded"),
             lambda: self.connections.reconnect_account(
                 ADMIN_OWNER_ID, self.sign_in_code(self.account),
                 connection_id=self.connection_id,
             )),
        )
        for name, endpoint, answer, send in requests:
            with self.subTest(name):
                self.google.answer(endpoint, answer)
                with self.assertRaises(GoogleTooManyRequestsError) as raised:
                    send()
                self.assertNotIsInstance(raised.exception, RequestLimitError)
                self._assert_host_was_told_once()
                del self.google.before[endpoint]

    def test_checks_of_the_files_after_a_reconnection(self) -> None:
        self.google.answer("file", drive_error(403, "rateLimitExceeded"))
        self.assertEqual(
            self.connections.check_files(ADMIN_OWNER_ID, self.connection_id, [_FILE]), {},
        )
        self._assert_host_was_told_once()

    def test_host_is_told_while_no_lock_is_held(self) -> None:
        """The email can take seconds."""
        held: list[int] = []
        self.send_alert.side_effect = lambda **_: held.append(len(self.connections._locks._locks))
        self.google.answer("sheets", sheets_error(429, "RESOURCE_EXHAUSTED"))
        with self.assertRaises(GoogleTooManyRequestsError):
            self._get_file_sheets()
        self.assertEqual(held, [0])

    def test_limit_of_relayport_itself_is_not_googles_refusal(self) -> None:
        for _ in range(MAX_OTHER_READS_PER_ACCOUNT):
            self._get_file_sheets()
        reads = self.google.calls["sheets"]
        with self.assertRaises(RequestLimitError):
            self._get_file_sheets()
        self.assertEqual(self.google.calls["sheets"], reads)
        self.send_alert.assert_not_called()


class TestDisconnect(GoogleConnectionsTestCase):
    def test_last_connection_ends_the_access_at_google(self) -> None:
        connection_id = self.connect_account()
        self.connections.disconnect(ADMIN_OWNER_ID, connection_id)
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.google.revoked, [self.account.email])
        with self.assertRaises(ConnectionNotFoundError):
            self.connections.get_access_token(ADMIN_OWNER_ID, connection_id)
        with self.assertRaises(ConnectionNotFoundError):
            self.connections.disconnect(ADMIN_OWNER_ID, connection_id)

    def test_another_user_with_the_same_account_keeps_their_access(self) -> None:
        admins, users = self.connect_account(), self.connect_account(USER_OWNER_ID)
        self.connections.disconnect(ADMIN_OWNER_ID, admins)
        self.assertEqual(self.google.calls["revoke"], 0)
        kept = self.connections.get_access_token(USER_OWNER_ID, users)
        self.connections.get_access_token(USER_OWNER_ID, users, refused=kept)
        # The last one ends it.
        self.connections.disconnect(USER_OWNER_ID, users)
        self.assertEqual(self.google.calls["revoke"], 1)

    def test_connection_of_another_user_is_not_found(self) -> None:
        connection_id = self.connect_account()
        with self.assertRaises(ConnectionNotFoundError):
            self.connections.disconnect(USER_OWNER_ID, connection_id)
        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(self.google.calls["revoke"], 0)

    def test_google_down_does_not_keep_the_row(self) -> None:
        connection_id = self.connect_account()
        self.google.answer("revoke", httpx.ReadTimeout("slow"))
        with self.assertLogs("google.connections", logging.WARNING):
            self.connections.disconnect(ADMIN_OWNER_ID, connection_id)
        self.assertEqual(self.stored(), [])

    def test_token_that_cannot_be_read_is_deleted_without_asking_google(self) -> None:
        connection_id = self.connect_account()
        with connect() as conn:
            conn.execute(
                "UPDATE google_connections SET refresh_token = 'not an encrypted value'"
                " WHERE id = ?", (connection_id,),
            )
            conn.commit()
        deleted = threading.Event()
        with self.assertLogs("google.connections", logging.WARNING) as logs:
            self.connections.disconnect(ADMIN_OWNER_ID, connection_id, on_deleted=deleted.set)
        self.assertIn("access was not ended at Google", logs.output[-1])
        self.assertTrue(deleted.is_set())
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.google.calls["revoke"], 0)
        # Nothing was revoked, so a sign-in under way is not refused.
        self.connections.connect_account(
            USER_OWNER_ID, self.sign_in_code(self.account, began_at=0.0), file_id=_FILE,
        )

    def test_works_without_a_client(self) -> None:
        """The host can turn Google off: users must still be able to leave."""
        connection_id = self.connect_account()
        self.connections = self.make_connections(None)
        self.assertEqual(len(self.stored()), 1)
        self.connections.disconnect(ADMIN_OWNER_ID, connection_id)
        self.assertEqual(self.google.calls["revoke"], 1)

    def test_sign_in_that_began_before_the_revocation_is_refused(self) -> None:
        connection_id = self.connect_account()
        code = self.sign_in_code(self.account, began_at=60.0)
        self.monotonic_now = 70.0
        self.connections.disconnect(ADMIN_OWNER_ID, connection_id)
        with self.assertRaises(SignInOverlapsDisconnectError):
            self.connections.connect_account(USER_OWNER_ID, code, file_id=_FILE)
        self.assertEqual(self.stored(USER_OWNER_ID), [])
        # Another account is not concerned, nor a sign-in that began later.
        other = self.add_google_account("other@example.com")
        self.connect_account(USER_OWNER_ID, other)
        later = self.sign_in_code(self.account, began_at=71.0)
        self.connections.connect_account(USER_OWNER_ID, later, file_id=_FILE)

    def test_revocations_are_not_remembered_forever(self) -> None:
        for number in range(3):
            account = self.add_google_account(f"{number}@example.com")
            self.connections.disconnect(ADMIN_OWNER_ID, self.connect_account(account=account))
            self.monotonic_now += 2000
        self.assertEqual(len(self.connections._revocation_ends), 2)


class TestConcurrency(GoogleConnectionsTestCase):
    """Two operations at once. One is held inside its request to Google."""

    def setUp(self) -> None:
        super().setUp()
        self.executor = ThreadPoolExecutor(4)
        self.addCleanup(self.executor.shutdown)
        self.is_at_google = threading.Event()
        self.may_answer = threading.Event()
        self.addCleanup(self.may_answer.set)

    def _hold(self, endpoint: str) -> None:
        def wait() -> None:
            self.is_at_google.set()
            self.may_answer.wait(5)

        self.google.before[endpoint] = wait

    def _start_and_wait_for_google(self, call: Callable[[], _ResultT]) -> "Future[_ResultT]":
        future = self.executor.submit(call)
        self.assertTrue(self.is_at_google.wait(5))
        return future

    def _start_and_wait_for_lock(self, call: Callable[[], _ResultT]) -> "Future[_ResultT]":
        """Start *call* and return once it waits for the account's lock."""
        future = self.executor.submit(call)
        deadline = threading.Event()
        for _ in range(500):
            if any(count > 1 for _, count in list(self.connections._locks._locks.values())):
                return future
            if future.done():
                break
            deadline.wait(0.01)
        raise AssertionError("it did not wait for the account's lock")

    def test_two_callers_refresh_once(self) -> None:
        connection_id = self.connect_account()
        kept = self.connections.get_access_token(ADMIN_OWNER_ID, connection_id)
        self._hold("refresh")

        def refresh() -> str:
            return self.connections.get_access_token(ADMIN_OWNER_ID, connection_id, refused=kept)

        first = self._start_and_wait_for_google(refresh)
        second = self._start_and_wait_for_lock(refresh)
        self.may_answer.set()
        self.assertEqual(first.result(5), second.result(5))
        self.assertEqual(self.google.calls["refresh"], 1)

    def test_refresh_that_fails_does_not_end_a_reconnect_made_meanwhile(self) -> None:
        connection_id = self.connect_account()
        kept = self.connections.get_access_token(ADMIN_OWNER_ID, connection_id)
        self.google.end_access(self.account)
        self._hold("refresh")
        refresh = self._start_and_wait_for_google(
            lambda: self.connections.get_access_token(
                ADMIN_OWNER_ID, connection_id, refused=kept,
            ),
        )
        code = self.sign_in_code(self.account)
        reconnect = self._start_and_wait_for_lock(
            lambda: self.connections.reconnect_account(
                ADMIN_OWNER_ID, code, connection_id=connection_id,
            ),
        )
        self.may_answer.set()
        with self.assertRaises(ConnectionEndedError):
            refresh.result(5)
        self.assertIsNone(reconnect.result(5).ended_at)
        self.assertIsNone(self.stored()[0].ended_at)
        self.connections.get_access_token(ADMIN_OWNER_ID, connection_id)

    def test_token_replaced_by_another_process_is_not_ended(self) -> None:
        connection_id = self.connect_account()
        kept = self.connections.get_access_token(ADMIN_OWNER_ID, connection_id)
        self.google.end_access(self.account)
        self._hold("refresh")
        refresh = self._start_and_wait_for_google(
            lambda: self.connections.get_access_token(
                ADMIN_OWNER_ID, connection_id, refused=kept,
            ),
        )
        # Its own locks, like the container that replaces this one in a deploy.
        self.make_connections(CLIENT).reconnect_account(
            ADMIN_OWNER_ID, self.sign_in_code(self.account), connection_id=connection_id,
        )
        self.may_answer.set()
        with self.assertRaises(GoogleUnavailableError):
            refresh.result(5)
        self.assertIsNone(self.stored()[0].ended_at)

    def test_sign_in_of_another_user_during_the_revocation_is_not_stored_dead(self) -> None:
        connection_id = self.connect_account()
        self._hold("revoke")
        disconnect = self._start_and_wait_for_google(
            lambda: self.connections.disconnect(ADMIN_OWNER_ID, connection_id),
        )
        code = self.sign_in_code(self.account, began_at=self.monotonic_now)
        sign_in = self._start_and_wait_for_lock(
            lambda: self.connections.connect_account(USER_OWNER_ID, code, file_id=_FILE),
        )
        self.may_answer.set()
        disconnect.result(5)
        with self.assertRaises(SignInOverlapsDisconnectError):
            sign_in.result(5)
        self.assertEqual(self.stored(USER_OWNER_ID), [])

    def test_two_users_disconnecting_together_revoke_once(self) -> None:
        for _ in range(10):
            admins, users = self.connect_account(), self.connect_account(USER_OWNER_ID)
            self.google.calls.clear()
            both = [
                self.executor.submit(self.connections.disconnect, owner_id, connection_id)
                for owner_id, connection_id in (
                    (ADMIN_OWNER_ID, admins), (USER_OWNER_ID, users),
                )
            ]
            for future in both:
                future.result(5)
            self.assertEqual(self.google.calls["revoke"], 1)
            # The next round's sign-ins begin after this revocation.
            self.connections._revocation_ends.clear()

    def test_on_deleted_is_called_before_google_is_asked(self) -> None:
        connection_id = self.connect_account()
        deleted = threading.Event()
        self._hold("revoke")
        disconnect = self._start_and_wait_for_google(
            lambda: self.connections.disconnect(
                ADMIN_OWNER_ID, connection_id, on_deleted=deleted.set,
            ),
        )
        self.assertTrue(deleted.is_set())
        self.assertFalse(disconnect.done())
        self.may_answer.set()
        disconnect.result(5)
