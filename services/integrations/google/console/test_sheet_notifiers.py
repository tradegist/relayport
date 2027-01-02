"""The notifier endpoints for a Google Sheet, with real connections and a fake Google.

The user code sandbox and the relay's clock are the only other stand-ins:
the checks of a save, the store and the queue are the product's own.
"""

import asyncio
import json
import sqlite3
import threading
import time
import unittest.mock
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from aiohttp import ClientResponse

from integrations.google.connections import GoogleConnections
from integrations.google.console import routes as google_routes
from integrations.google.console.test_routes import (
    CONNECTIONS_PATH,
    EMAIL,
    FILE_ID,
    GoogleRoutesTestCase,
)
from integrations.google.sheet_access import GoogleSheetAccess
from integrations.google.test_support import drive_error, sheets_error
from integrations.google.user_messages import FILE_NOT_CHECKED
from relay_core.console.google_calls import MAX_CALLS_PER_OWNER, MAX_FILE_CHECKS_PER_MINUTE
from relay_core.console.notifiers import queue_status
from relay_core.console.notifiers.google_sheet_checks import MAX_SHEET_CHANGES_PER_MINUTE
from relay_core.console.sandbox_code.code_runs import MAX_CONCURRENT_CODE_CHECKS
from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.console.test_support import (
    NOTIFIERS_PATH,
    USER_NAME,
    USER_PASSWORD,
)
from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers, RelayPortPause
from relay_core.deliveries.store import DeliveryKey
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.trade_queue.code_error import CodeErrorDetail, CodeLine
from relay_core.deliveries.trade_queue.failing_notifiers.rules import to_epoch
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue, TradesToQueue
from relay_core.deliveries.trade_queue.test_support import make_trades, record_database_work
from relay_core.encryption.stored_value import decrypt_value
from relay_core.integration import Integration
from relay_core.main import register_integrations_with_notifiers
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.google_sheet.sheet_access import register_sheet_access
from relay_core.notifier.google_sheet.test_support import CODE, FakeCodeRuns, make_record
from relay_core.notifier.records import row_from_record
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.client import (
    SandboxBusyError,
    SandboxError,
    SandboxTooSlowError,
    SandboxUnreachableError,
)
from relay_core.user_code_sandbox.reply import CodeStackFrame, UserCodeError

_OTHER_CODE = "return ['other'];"
_OTHER_FILE = "file-id-9876543210"


class _SheetRoutesTestCase(GoogleRoutesTestCase):
    async def asyncSetUp(self) -> None:
        self.code_runs = FakeCodeRuns()
        patcher = unittest.mock.patch(
            "relay_core.console.sandbox_code.code_runs.run_user_code", self.code_runs,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(register_sheet_access, None)
        await super().asyncSetUp()
        self.auth = await self._login()
        self.connection_id = await self.connect_account(self.auth)
        self.google.calls.clear()

    def make_integrations(self) -> list[Integration]:
        integrations = super().make_integrations()
        register_integrations_with_notifiers(integrations)
        return integrations

    def settings(self, **changes: Any) -> dict[str, Any]:
        return {
            "connectionId": self.connection_id, "fileId": FILE_ID, "sheetId": 0,
            "sandboxCode": CODE, "keepUnsentDays": 7, "saveLastCodeError": True, **changes,
        }

    def body(self, **changes: Any) -> dict[str, Any]:
        return {
            "type": "google_sheet", "name": "Journal", "enabled": True, "relays": None,
            "settings": self.settings(), **changes,
        }

    async def post(
        self, body: dict[str, Any], *, path: str = NOTIFIERS_PATH,
        auth: dict[str, str] | None = None,
    ) -> ClientResponse:
        return await self.client.post(path, json=body, headers=auth or self.auth)

    async def patch(self, notifier_id: str, **changes: Any) -> ClientResponse:
        return await self.client.patch(
            f"{NOTIFIERS_PATH}/{notifier_id}", json={"type": "google_sheet", **changes},
            headers=self.auth,
        )

    def forget_when_they_were_turned_on(self) -> None:
        """So that a failure counts whatever its time, next to the real clock."""
        with connect(self.db_path) as conn:
            conn.execute("UPDATE notifiers SET turned_on_at = NULL")
            conn.commit()

    async def create_sheet(self, **changes: Any) -> dict[str, Any]:
        resp = await self.post(self.body(**changes))
        self.assertEqual(resp.status, 201, await resp.text())
        created: dict[str, Any] = await resp.json()
        self.google.calls.clear()
        self.code_runs.runs.clear()
        return created

    async def assert_field_error(
        self, resp: ClientResponse, field: str, message: str, *, status: int = 400,
    ) -> None:
        self.assertEqual(resp.status, status, await resp.text())
        fields = (await resp.json())["fields"]
        self.assertEqual(list(fields), [field])
        self.assertIn(message, fields[field])

    def stored_settings(self, notifier_id: str) -> dict[str, Any]:
        with connect(self.db_path) as conn:
            row = OwnedNotifiers(conn, self.admin_owner_id).get_notifier(notifier_id)
        if row is None:
            raise AssertionError("no such notifier")
        settings: dict[str, Any] = json.loads(row.settings_json)
        return settings

    def queue_trades(self, notifier_id: str, *, count: int = 1) -> DeliveryKey:
        key = DeliveryKey(relay_id=RelayId("ibkr"), delivery_id="d1", notifier_id=notifier_id)
        now = int(time.time())
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).queue_trades([TradesToQueue(
                key=key, notifier_name="Journal", broker="ibkr", trades=make_trades(count),
                keep_until=now + 86400, has_debug_override=False,
            )], now=now)
        return key


class TestSave(_SheetRoutesTestCase):
    async def test_create(self) -> None:
        self.file.name = "Trades of the year"
        resp = await self.post(self.body())
        self.assertEqual(resp.status, 201, await resp.text())
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        view = await resp.json()
        # The names are Google's.
        self.assertEqual(view["settings"], self.settings(
            fileName="Trades of the year", sheetName="Sheet1",
        ))
        self.assertEqual((view["type"], view["lastProblem"]), ("google_sheet", None))
        self.assertEqual(view["waitingTradeCount"], 0)
        self.assertNotIn("secrets", view)
        # The code is parsed and not run: no trade is sent with it.
        self.assertEqual(self.code_runs.runs, [(CODE, [])])
        self.assertEqual(
            {name: self.google.calls[name] for name in ("file", "sheets", "append")},
            {"file": 1, "sheets": 1, "append": 0},
        )
        [live] = self.relays["ibkr"].notifiers
        self.assertEqual(live.instance_label, view["id"])
        listed = await (await self.client.get(NOTIFIERS_PATH, headers=self.auth)).json()
        self.assertEqual(listed["notifiers"], [view])

    async def test_only_what_changed_is_checked(self) -> None:
        created = await self.create_sheet()
        for changes, runs, requests in (
            ({"name": "Renamed", "enabled": False, "relays": ["ibkr"]}, 0, 0),
            ({"settings": self.settings(keepUnsentDays=1)}, 0, 0),
            ({"settings": self.settings(sandboxCode=_OTHER_CODE, keepUnsentDays=1)}, 1, 0),
        ):
            with self.subTest(str(changes)):
                self.code_runs.runs.clear()
                resp = await self.patch(created["id"], **changes)
                self.assertEqual(resp.status, 200, await resp.text())
                self.assertEqual(
                    (len(self.code_runs.runs), self.google.calls.total()), (runs, requests),
                )
        # The names are still there after a save that did not ask Google.
        self.assertEqual(self.stored_settings(created["id"])["fileName"], "Trades 2026")
        self.assertEqual(self.stored_settings(created["id"])["sandboxCode"], _OTHER_CODE)

    async def test_another_sheet_and_another_file_are_checked(self) -> None:
        created = await self.create_sheet()
        self.file.sheets.append(
            {"properties": {"sheetId": 7, "title": "Second", "sheetType": "GRID"}},
        )
        resp = await self.patch(created["id"], settings=self.settings(sheetId=7))
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual((await resp.json())["settings"]["sheetName"], "Second")
        self.assertEqual(self.code_runs.runs, [])
        self.account.add_file(_OTHER_FILE)
        resp = await self.patch(created["id"], settings=self.settings(fileId=_OTHER_FILE))
        # Never chosen in Google's window.
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.stored_settings(created["id"])["fileId"], FILE_ID)

    async def test_code_that_does_not_parse(self) -> None:
        self.code_runs.errors = [UserCodeError("unexpected token", 3, "syntax_error")]
        resp = await self.post(self.body())
        await self.assert_field_error(resp, "settings.sandboxCode", "Line 3: unexpected token")
        self.assertEqual((self._stored_count(), self.google.calls.total()), (0, 0))

    async def test_invalid_settings_name_their_field(self) -> None:
        for changes, field in (
            ({"sandboxCode": " "}, "settings.sandboxCode"),
            ({"sandboxCode": "x" * 10_241}, "settings.sandboxCode"),
            ({"keepUnsentDays": 31}, "settings.keepUnsentDays"),
            ({"saveLastCodeError": "no"}, "settings.saveLastCodeError"),
            ({"sheetId": -1}, "settings.sheetId"),
            ({"fileName": "mine"}, "settings.fileName"),
        ):
            with self.subTest(field):
                resp = await self.post(self.body(settings=self.settings(**changes)))
                await self.assert_field_error(resp, field, "")
        self.assertEqual((self.code_runs.runs, self.google.calls.total()), ([], 0))

    async def test_what_google_refuses(self) -> None:
        for change, field, message in (
            ({"trashed": True}, "settings.fileId", "in the bin"),
            ({"trashed": False, "can_edit": False}, "settings.fileId", "only view"),
            ({"can_edit": True, "sheets": []}, "settings.sheetId", "This sheet is gone"),
        ):
            for name, value in change.items():
                setattr(self.file, name, value)
            with self.subTest(message):
                resp = await self.post(self.body())
                await self.assert_refused(resp, 400, message)
                await self.assert_field_error(resp, field, message)
        self.assertEqual(self._stored_count(), 0)

    async def test_when_google_gives_no_answer_nothing_is_stored(self) -> None:
        created = await self.create_sheet()
        for answer, status in (
            (httpx.ReadTimeout("x"), 502), (drive_error(500, "internalError"), 502),
            (drive_error(403, "accessNotConfigured"), 502),
        ):
            self.google.answer("file", answer)
            resp = await self.patch(created["id"], settings=self.settings(sheetId=3))
            await self.assert_refused(resp, status, "Google")
        self.assertEqual(self.stored_settings(created["id"])["sheetId"], 0)
        # What needs neither of the two still saves.
        self.assertEqual((await self.patch(created["id"], enabled=False)).status, 200)

    async def test_when_the_sandbox_gives_no_answer_nothing_is_stored(self) -> None:
        for error, status in (
            (SandboxUnreachableError("x"), 503), (SandboxBusyError("x"), 503),
            (SandboxTooSlowError("x"), 504), (SandboxError("x"), 502),
        ):
            self.code_runs.errors = [error]
            await self.assert_refused(await self.post(self.body()), status, "sandbox")
        self.assertEqual((self._stored_count(), self.google.calls.total()), (0, 0))

    async def test_account_whose_access_ended(self) -> None:
        self.google.end_access(self.account)
        resp = await self.post(self.body())
        await self.assert_refused(resp, 409, "Reconnect it")
        await self.assert_field_error(resp, "settings.connectionId", "Reconnect it", status=409)

    async def test_type_never_changes(self) -> None:
        sheet = await self.create_sheet()
        webhook = await self._create(self.auth)
        resp = await self.patch(webhook["id"], settings=self.settings())
        await self.assert_field_error(resp, "type", "cannot change")
        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{sheet['id']}", json={"type": "webhook", "name": "x"},
            headers=self.auth,
        )
        await self.assert_field_error(resp, "type", "cannot change")
        self.assertEqual((self.code_runs.runs, self.google.calls.total()), ([], 0))

    async def test_deleted_notifier_loses_what_waits(self) -> None:
        created = await self.create_sheet()
        self.queue_trades(created["id"])
        resp = await self.client.delete(f"{NOTIFIERS_PATH}/{created['id']}", headers=self.auth)
        self.assertEqual(resp.status, 204)
        with connect_deliveries_db() as conn:
            (count,) = conn.execute("SELECT COUNT(*) FROM trade_queue_parts").fetchone()
        self.assertEqual(count, 0)


class TestSaveThatIsHeldUp(_SheetRoutesTestCase):
    """The checks run outside the lock: nobody else waits for them."""

    async def _hold_up(
        self, held_up: asyncio.Task[ClientResponse], reached: threading.Event,
        release: threading.Event,
    ) -> ClientResponse:
        self.assertTrue(await asyncio.to_thread(reached.wait, 5))
        # Another change goes through meanwhile.
        created = await asyncio.wait_for(self._create(self.auth), 5)
        self.assertFalse(held_up.done())
        self.assertFalse(self.app[CONSOLE_STATE_KEY].mutation_lock.locked())
        self.assertTrue(created["id"])
        release.set()
        return await asyncio.wait_for(held_up, 5)

    async def test_by_google(self) -> None:
        reached, release = threading.Event(), threading.Event()

        def wait() -> None:
            reached.set()
            release.wait(5)

        self.google.before["file"] = wait
        task = asyncio.get_running_loop().create_task(self.post(self.body()))
        resp = await self._hold_up(task, reached, release)
        self.assertEqual(resp.status, 201, await resp.text())

    async def test_by_the_sandbox(self) -> None:
        reached, release = threading.Event(), threading.Event()

        def wait() -> None:
            reached.set()
            release.wait(5)

        self.code_runs.before_run = wait
        task = asyncio.get_running_loop().create_task(self.post(self.body()))
        resp = await self._hold_up(task, reached, release)
        self.assertEqual(resp.status, 201, await resp.text())

    async def _change_during_the_check(
        self, notifier_id: str | None, meanwhile: Any, settings: dict[str, Any],
    ) -> ClientResponse:
        """Save *settings*, with *meanwhile* done while Google is asked about them.

        For a new notifier when *notifier_id* is None.
        """
        reached, release = threading.Event(), threading.Event()

        def wait() -> None:
            self.google.before.clear()
            reached.set()
            release.wait(5)

        self.google.before["sheets"] = wait
        task = asyncio.get_running_loop().create_task(
            self.post(self.body(settings=settings)) if notifier_id is None
            else self.patch(notifier_id, settings=settings),
        )
        self.assertTrue(await asyncio.to_thread(reached.wait, 5))
        await meanwhile()
        release.set()
        return await asyncio.wait_for(task, 5)

    async def test_settings_that_changed_meanwhile_are_not_written_over(self) -> None:
        created = await self.create_sheet()
        self.file.sheets.append(
            {"properties": {"sheetId": 7, "title": "Second", "sheetType": "GRID"}},
        )

        async def save_other_code() -> None:
            resp = await self.patch(created["id"], settings=self.settings(sandboxCode=_OTHER_CODE))
            self.assertEqual(resp.status, 200, await resp.text())

        resp = await self._change_during_the_check(
            created["id"], save_other_code, self.settings(sheetId=7),
        )
        await self.assert_refused(resp, 409, "changed meanwhile")
        stored = self.stored_settings(created["id"])
        self.assertEqual((stored["sandboxCode"], stored["sheetId"]), (_OTHER_CODE, 0))

    async def test_account_disconnected_meanwhile_is_not_stored(self) -> None:
        created = await self.create_sheet()
        self.file.sheets.append(
            {"properties": {"sheetId": 7, "title": "Second", "sheetType": "GRID"}},
        )

        async def disconnect() -> None:
            # Only the row: Google answers the check that goes on.
            with connect(self.db_path) as conn:
                conn.execute("DELETE FROM google_connections")
                conn.commit()

        resp = await self._change_during_the_check(
            created["id"], disconnect, self.settings(sheetId=7),
        )
        await self.assert_field_error(resp, "settings.connectionId", "not connected")
        self.assertEqual(self.stored_settings(created["id"])["sheetId"], 0)

    async def test_account_disconnected_while_a_new_notifier_is_checked(self) -> None:
        async def disconnect() -> None:
            with connect(self.db_path) as conn:
                conn.execute("DELETE FROM google_connections")
                conn.commit()

        resp = await self._change_during_the_check(None, disconnect, self.settings())
        await self.assert_field_error(resp, "settings.connectionId", "not connected")
        self.assertEqual(self._stored_count(), 0)

    async def test_notifier_deleted_meanwhile(self) -> None:
        created = await self.create_sheet()
        self.file.sheets.append(
            {"properties": {"sheetId": 7, "title": "Second", "sheetType": "GRID"}},
        )

        async def delete() -> None:
            await self.client.delete(f"{NOTIFIERS_PATH}/{created['id']}", headers=self.auth)

        resp = await self._change_during_the_check(created["id"], delete, self.settings(sheetId=7))
        self.assertEqual((resp.status, self._stored_count()), (404, 0))


class TestDisconnectedAccount(_SheetRoutesTestCase):
    async def test_notifier_can_still_be_renamed_paused_and_given_new_code(self) -> None:
        created = await self.create_sheet()
        resp = await self.client.delete(
            f"{CONNECTIONS_PATH}/{self.connection_id}", headers=self.auth,
        )
        self.assertEqual(resp.status, 204)
        for changes in (
            {"name": "x"}, {"enabled": False},
            {"settings": self.settings(sandboxCode=_OTHER_CODE)},
        ):
            resp = await self.patch(created["id"], **changes)
            self.assertEqual(resp.status, 200, await resp.text())
        resp = await self.patch(created["id"], settings=self.settings(sheetId=1))
        await self.assert_field_error(resp, "settings.connectionId", "not connected")
        resp = await self.post(self.body())
        await self.assert_field_error(resp, "settings.connectionId", "not connected")


class TestReconnectedAccount(_SheetRoutesTestCase):
    """An account with notifiers whose access Google ended."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.account.add_file(_OTHER_FILE)
        self.account.picked.add(_OTHER_FILE)
        self.first = await self.create_sheet(name="First")
        self.second = await self.create_sheet(
            name="Second", enabled=False, settings=self.settings(fileId=_OTHER_FILE),
        )
        self.google.end_access(self.account)

    async def _start(self) -> str:
        return await self.start(
            self.auth, {"purpose": "reconnect", "connectionId": self.connection_id},
        )

    async def _complete(self, address: str, *offered_file_ids: str) -> dict[str, Any]:
        resp = await self.complete(self.auth, self.google.sign_in(
            address, self.account, offered_file_ids=offered_file_ids,
        ))
        self.assertEqual(resp.status, 200, await resp.text())
        result: dict[str, Any] = await resp.json()
        return result

    async def test_google_offers_the_files_and_each_is_checked(self) -> None:
        self.account.picked.clear()
        address = await self._start()
        self.assertEqual(
            parse_qs(urlsplit(address).query)["file_ids"], [f"{FILE_ID},{_OTHER_FILE}"],
        )
        result = await self._complete(address, FILE_ID, _OTHER_FILE)
        self.assertEqual(result["fileProblems"], [])
        self.assertEqual(result["connection"]["notifiers"], [
            {"id": self.first["id"], "name": "First"},
            {"id": self.second["id"], "name": "Second"},
        ])
        self.assertEqual(self.google.calls["file"], 2)

    async def test_file_that_was_left_out_is_to_be_chosen_again(self) -> None:
        self.account.picked.clear()
        result = await self._complete(await self._start(), FILE_ID)
        (problem,) = result["fileProblems"]
        self.assertIn("Choose the file again", problem.pop("message"))
        self.assertEqual(problem, {
            "notifierId": self.second["id"], "notifierName": "Second", "wasChecked": True,
        })

    async def test_google_without_an_answer_leaves_the_account_reconnected(self) -> None:
        self.google.answer("file", httpx.ReadTimeout("slow"))
        result = await self._complete(await self._start(), FILE_ID, _OTHER_FILE)
        self.assertIsNone(result["connection"]["endedAt"])
        self.assertEqual(
            [(problem["notifierName"], problem["wasChecked"], problem["message"])
             for problem in result["fileProblems"]],
            [(name, False, FILE_NOT_CHECKED) for name in ("First", "Second")],
        )
        (connection,) = await self.list_connections(self.auth)
        self.assertIsNone(connection["endedAt"])

    async def test_waiting_trades_are_due_at_once(self) -> None:
        key = self.queue_trades(self.first["id"])
        now = int(time.time())
        with connect_deliveries_db() as conn:
            queue = OwnedTradeQueue(conn, self.admin_owner_id)
            queue.record_failure(
                key, error="Google access ended", owner_detail="", next_attempt_at=now + 9999,
                try_round=0, now=now,
            )
        await self._complete(await self._start(), FILE_ID, _OTHER_FILE)
        with connect_deliveries_db() as conn:
            ((next_attempt_at,),) = conn.execute("SELECT next_attempt_at FROM deliveries")
        self.assertLess(next_attempt_at, now + 60)

    async def test_its_notifiers_fail_anew_before_a_pause_and_a_paused_one_stays_paused(
        self,
    ) -> None:
        now = int(time.time())
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_counted_failure(
                self.first["id"], try_round=0, now=now,
            )
        with connect(self.db_path) as conn:
            conn.execute(
                "UPDATE notifiers SET paused_by_relayport_at = '2027-01-07T14:20:00Z',"
                " paused_after_days = 7 WHERE id = ?", (self.second["id"],),
            )
            conn.commit()
        await self._complete(await self._start(), FILE_ID, _OTHER_FILE)
        with connect_deliveries_db() as conn:
            state = OwnedTradeQueue(conn, self.admin_owner_id).get_notifier_state(self.first["id"])
        self.assertEqual((state.failing_since, state.last_counted_failure_at), (now, None))
        with connect(self.db_path) as conn:
            second = OwnedNotifiers(conn, self.admin_owner_id).get_notifier(self.second["id"])
        if second is None:
            raise AssertionError("no such notifier")
        self.assertFalse(second.enabled)
        self.assertIsNotNone(second.relayport_pause)

    async def test_sheet_notifier_that_cannot_be_read_leaves_the_account_reconnected(
        self,
    ) -> None:
        address = await self._start()
        self._store_sheet_notifier_that_cannot_be_read()
        with self.assertLogs("google.account_notifiers", level="ERROR") as logs:
            result = await self._complete(address, FILE_ID, _OTHER_FILE)
        self.assertIsNone(result["connection"]["endedAt"])
        self.assertEqual((result["connection"]["notifiers"], result["fileProblems"]), ([], []))
        self.assertEqual(self.google.calls["file"], 0)
        (line,) = logs.output
        self.assertIn(f"{self.connection_id}: its notifiers could not be read", line)
        self.assertIn("(StoreCorruptError) — the connection is stored", line)
        self.assertNotIn("unreadable", line)

    async def test_sheet_notifier_that_cannot_be_read_starts_a_reconnection_without_files(
        self,
    ) -> None:
        self._store_sheet_notifier_that_cannot_be_read()
        with self.assertLogs("google.account_notifiers", level="ERROR") as logs:
            address = await self._start()
        parameters = parse_qs(urlsplit(address).query)
        self.assertNotIn("file_ids", parameters)
        self.assertNotIn("trigger_onepick", parameters)
        self.assertEqual(parameters["login_hint"], [EMAIL])
        (line,) = logs.output
        self.assertIn(f"{self.connection_id}: its notifiers could not be read", line)
        self.assertIn("(StoreCorruptError) — the reconnection starts without", line)
        self.assertNotIn("unreadable", line)
        resp = await self.client.get(CONNECTIONS_PATH, headers=self.auth)
        self.assertEqual(resp.status, 500, await resp.text())

    async def test_sheet_notifier_that_cannot_be_read_leaves_a_chosen_file_connected(
        self,
    ) -> None:
        back = await self.go_to_google(self.auth)
        self._store_sheet_notifier_that_cannot_be_read()
        with self.assertLogs("google.account_notifiers", level="ERROR"):
            resp = await self.complete(self.auth, back)
        self.assertEqual(resp.status, 200, await resp.text())
        result = await resp.json()
        self.assertIsNone(result["connection"]["endedAt"])
        self.assertEqual(result["spreadsheet"]["id"], FILE_ID)
        self.assertEqual((result["connection"]["notifiers"], result["fileProblems"]), ([], []))

    async def test_webhook_that_cannot_be_read_leaves_the_list_of_accounts_answering(
        self,
    ) -> None:
        self._store_webhook_that_cannot_be_read()
        (connection,) = await self.list_connections(self.auth)
        self.assertEqual(connection["notifiers"], [
            {"id": self.first["id"], "name": "First"},
            {"id": self.second["id"], "name": "Second"},
        ])

    async def test_webhook_that_cannot_be_read_leaves_a_reconnection_complete(self) -> None:
        self.account.picked.clear()
        self._store_webhook_that_cannot_be_read()
        with self.assertNoLogs("google.account_notifiers", level="ERROR"):
            address = await self._start()
            result = await self._complete(address, FILE_ID, _OTHER_FILE)
        self.assertEqual(
            parse_qs(urlsplit(address).query)["file_ids"], [f"{FILE_ID},{_OTHER_FILE}"],
        )
        self.assertIsNone(result["connection"]["endedAt"])
        self.assertEqual(result["fileProblems"], [])
        self.assertEqual(result["connection"]["notifiers"], [
            {"id": self.first["id"], "name": "First"},
            {"id": self.second["id"], "name": "Second"},
        ])
        self.assertEqual(self.google.calls["file"], 2)

    async def test_list_of_accounts_decrypts_the_sheet_notifiers_only(self) -> None:
        """An open console keeps asking for the list: no secret of a webhook is read for it."""
        with connect(self.db_path) as conn:
            OwnedNotifiers(conn, self.admin_owner_id).insert_notifier(
                self._make_webhook_row("webhook"),
            )
        with unittest.mock.patch(
            "relay_core.console_db.notifiers.decrypt_value", wraps=decrypt_value,
        ) as decrypt:
            (connection,) = await self.list_connections(self.auth)
        self.assertEqual(len(connection["notifiers"]), 2)
        self.assertEqual(
            sorted(call.args[1].row_key for call in decrypt.call_args_list),
            sorted([(self.first["id"],), (self.second["id"],)] * 2),
        )

    def _store_sheet_notifier_that_cannot_be_read(self) -> None:
        with connect(self.db_path) as conn:
            OwnedNotifiers(conn, self.admin_owner_id).insert_notifier(NotifierRow(
                id="unreadable", owner_id=self.admin_owner_id, type="google_sheet",
                name="Unreadable", enabled=True, relays=None, settings_json="{}",
                secrets_json="{}", created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
                turned_on_at=None, relayport_pause=None,
            ))

    def _make_webhook_row(self, notifier_id: str) -> NotifierRow:
        return NotifierRow(
            id=notifier_id, owner_id=self.admin_owner_id, type="webhook", name="Webhook",
            enabled=True, relays=None, settings_json='{"url": "https://example.com/hook"}',
            secrets_json='{"secret": "test-signing-secret-value"}',
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            turned_on_at=None, relayport_pause=None,
        )

    def _store_webhook_that_cannot_be_read(self) -> None:
        """Its stored secrets are no longer what was encrypted."""
        with connect(self.db_path) as conn:
            OwnedNotifiers(conn, self.admin_owner_id).insert_notifier(
                self._make_webhook_row("unreadable"),
            )
            conn.execute("UPDATE notifiers SET secrets = 'damaged' WHERE id = 'unreadable'")
            conn.commit()

    async def test_nothing_private_is_logged_or_emailed(self) -> None:
        with self.assertLogs(level="DEBUG") as logs:
            await self.client.get(CONNECTIONS_PATH, headers=self.auth)
            # A new relay process: no token is in memory.
            self.app[google_routes._GOOGLE_STATE_KEY].connections._access_tokens.clear()
            resp = await self.client.post(
                f"{CONNECTIONS_PATH}/{self.connection_id}/files/get-sheets",
                json={"fileId": FILE_ID}, headers=self.auth,
            )
            self.assertEqual(resp.status, 409)
            self.account.picked.clear()
            await self._complete(await self._start(), FILE_ID)
        self.send_alert.assert_called_once()
        said = [
            line for line in logs.output if ":httpx:" not in line and ":httpcore" not in line
        ]
        self.assertTrue(any("reconnected" in line for line in said))
        for line in (*said, str(self.send_alert.call_args)):
            for private in (
                CODE, FILE_ID, _OTHER_FILE, "Trades 2026", "Sheet1", EMAIL,
                *self.google.issued_secrets,
            ):
                self.assertNotIn(private, line)


class TestLimits(_SheetRoutesTestCase):
    async def test_file_checks_share_their_limit_with_the_lists_of_sheets(self) -> None:
        path = f"{CONNECTIONS_PATH}/{self.connection_id}/files/get-sheets"
        for _ in range(MAX_FILE_CHECKS_PER_MINUTE - 1):
            self.assertEqual((await self.post({"fileId": FILE_ID}, path=path)).status, 200)
        self.assertEqual((await self.post(self.body())).status, 201)
        resp = await self.post(self.body(name="One more"))
        await self.assert_refused(resp, 429, "Too many")
        self.assertIn("Retry-After", resp.headers)
        self.assertEqual((await self.post({"fileId": FILE_ID}, path=path)).status, 429)

    async def test_reads_of_the_form_for_one_google_account(self) -> None:
        """Whoever asks: the limit is what Google allows, not one of the user."""
        path = f"{CONNECTIONS_PATH}/{self.connection_id}/files/get-sheets"
        with unittest.mock.patch(
            "integrations.google.request_limits.MAX_OTHER_READS_PER_ACCOUNT", 2,
        ):
            # The sign-in of the test read the file, not its sheets.
            for _ in range(2):
                self.assertEqual((await self.post({"fileId": FILE_ID}, path=path)).status, 200)
            sheet_reads = self.google.calls["sheets"]
            refused_read = await self.post({"fileId": FILE_ID}, path=path)
            for resp in (refused_read, await self.post(self.body())):
                await self.assert_refused(resp, 429, "Try again in a minute")
            # Whole seconds, until the first read of the minute no longer counts.
            self.assertIn(int(refused_read.headers["Retry-After"]), range(1, 61))
        self.assertEqual(self.google.calls["sheets"], sheet_reads)
        self.assertEqual(self._stored_count(), 0)

    async def test_saves_and_test_rows_of_a_user(self) -> None:
        created = await self.create_sheet()
        test_path = f"{NOTIFIERS_PATH}/{created['id']}/test"
        with unittest.mock.patch("integrations.google.file_turns.MIN_GAP_S", 0.0):
            for number in range(MAX_SHEET_CHANGES_PER_MINUTE - 1):
                resp = (
                    await self.client.post(test_path, headers=self.auth) if number % 2
                    else await self.patch(created["id"], name=f"n{number}")
                )
                self.assertEqual(resp.status, 200, await resp.text())
        requests = self.google.calls.total()
        await self.assert_refused(await self.patch(created["id"], name="x"), 429, "Too many")
        await self.assert_refused(
            await self.client.post(test_path, headers=self.auth), 429, "Too many",
        )
        self.assertEqual(self.google.calls.total(), requests)
        # A webhook is not limited by them.
        await self._create(self.auth)

    async def test_calls_to_google_of_one_user_at_once(self) -> None:
        release = threading.Event()

        def hold_up() -> None:
            release.wait(5)

        self.google.before["file"] = hold_up
        tasks = [
            asyncio.get_running_loop().create_task(self.post(
                self.body(), path=f"{NOTIFIERS_PATH}/test",
            ))
            for _ in range(MAX_CALLS_PER_OWNER + 1)
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED, timeout=5)
            [refused] = done
            await self.assert_refused(await refused, 429, "Try again in a few seconds")
        finally:
            release.set()
            await asyncio.gather(*tasks)

    async def _save_while_code_is_checked_for(self, owners: list[OwnerId]) -> ClientResponse:
        """Save a notifier while the code of each of *owners* is being checked."""
        release = threading.Event()
        code_checks = self.app[CONSOLE_STATE_KEY].code_checks
        running = [code_checks.start(owner_id, release.wait, 5) for owner_id in owners]
        try:
            return await self.post(self.body())
        finally:
            release.set()
            await asyncio.gather(*running)

    async def test_save_is_not_held_up_by_the_previews_of_other_users(self) -> None:
        """Previews have threads and turns of their own, and a check goes before them."""
        release = threading.Event()
        previews = self.app[CONSOLE_STATE_KEY].previews
        running = previews.start(OwnerId("previewing-owner"), release.wait, 5)
        try:
            resp = await self.post(self.body())
        finally:
            release.set()
            await running
        self.assertEqual(resp.status, 201, await resp.text())
        self.assertEqual(self.code_runs.kinds, ["check"])

    async def test_save_while_the_users_code_is_checked_names_no_preview(self) -> None:
        resp = await self._save_while_code_is_checked_for([self.admin_owner_id])
        await self.assert_refused(resp, 429, "another check of your code is still going on")
        self.assertNotIn("preview", (await resp.json())["error"])
        self.assertEqual((self._stored_count(), self.code_runs.runs), (0, []))

    async def test_save_while_every_place_for_a_check_is_taken_names_no_preview(self) -> None:
        others = [OwnerId(f"other-owner-{number}") for number in range(MAX_CONCURRENT_CODE_CHECKS)]
        with self.assertLogs("console.sandbox_code", level="WARNING"):
            resp = await self._save_while_code_is_checked_for(others)
        await self.assert_refused(resp, 503, "too many checks of code are going on")
        self.assertEqual(resp.headers["Retry-After"], "10")
        self.assertNotIn("preview", (await resp.json())["error"])
        self.assertEqual((self._stored_count(), self.code_runs.runs), (0, []))


class TestTestRow(_SheetRoutesTestCase):
    async def _send(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = await self.client.post(path, json=body, headers=self.auth) if body else (
            await self.client.post(path, headers=self.auth)
        )
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        result: dict[str, Any] = await resp.json()
        return result

    async def test_one_row_that_is_no_trade(self) -> None:
        created = await self.create_sheet()
        result = await self._send(f"{NOTIFIERS_PATH}/{created['id']}/test")
        self.assertTrue(result["ok"], result)
        [[cell]] = self.file.rows[0]
        self.assertIn("test", str(cell["stringValue"]).lower())
        # The user's code is not run.
        self.assertEqual(self.code_runs.runs, [])

    async def test_unsaved_values_and_an_unsaved_patch(self) -> None:
        await self._send(f"{NOTIFIERS_PATH}/test", self.body())
        self.assertEqual((len(self.file.rows[0]), self._stored_count()), (1, 0))
        created = await self.create_sheet()
        self.file.sheets.append(
            {"properties": {"sheetId": 7, "title": "Second", "sheetType": "GRID"}},
        )
        await self._send(f"{NOTIFIERS_PATH}/{created['id']}/test", {
            "type": "google_sheet", "settings": self.settings(sheetId=7),
        })
        self.assertEqual(len(self.file.rows[7]), 1)
        self.assertEqual(self.stored_settings(created["id"])["sheetId"], 0)

    async def test_failures_say_what_to_do(self) -> None:
        created = await self.create_sheet()
        path = f"{NOTIFIERS_PATH}/{created['id']}/test"
        self.file.trashed = True
        result = await self._send(path)
        self.assertEqual((result["ok"], "in the bin" in result["detail"]), (False, True))
        self.file.trashed = False
        self.google.answer("append", sheets_error(400, "INVALID_ARGUMENT"))
        self.file.sheets = []
        with unittest.mock.patch("integrations.google.file_turns.MIN_GAP_S", 0.0):
            result = await self._send(path)
        self.assertIn("This sheet is gone", result["detail"])


class TestNameInUse(_SheetRoutesTestCase):
    async def test_second_sheet_notifier_of_a_name_is_refused_before_google_is_asked(self) -> None:
        await self.create_sheet(name="Journal")
        resp = await self.post(self.body(name="journal"))
        await self.assert_field_error(resp, "name", "Another notifier of this type has this name")
        self.assertEqual((self.google.calls, self.code_runs.runs), ({}, []))
        self.assertEqual(self._stored_count(), 1)

    async def test_rename_to_a_name_in_use_is_refused_before_google_is_asked(self) -> None:
        await self.create_sheet(name="Journal")
        other = await self.create_sheet(name="Options")
        resp = await self.patch(other["id"], name="Journal", settings=self.settings(sheetId=7))
        await self.assert_field_error(resp, "name", "Another notifier of this type has this name")
        self.assertEqual(self.google.calls, {})

    async def test_notifier_of_another_type_can_have_the_name(self) -> None:
        await self.create_sheet(name="Journal")
        webhook = await self._create(self.auth, name="Journal")
        self.assertEqual(webhook["type"], "webhook")
        self.assertEqual(self._stored_count(), 2)


class TestNamesOfARenamedFile(_SheetRoutesTestCase):
    """Reading the sheets of a file for the form stores what Google now calls them."""

    async def _read_sheets(self, file_id: str = FILE_ID) -> None:
        resp = await self.client.post(
            f"{CONNECTIONS_PATH}/{self.connection_id}/files/get-sheets",
            json={"fileId": file_id}, headers=self.auth,
        )
        self.assertEqual(resp.status, 200, await resp.text())

    def _names(self, notifier_id: str) -> tuple[str, str]:
        settings = self.stored_settings(notifier_id)
        return settings["fileName"], settings["sheetName"]

    async def test_notifiers_of_the_file_get_its_new_names(self) -> None:
        self.file.sheets.append(
            {"properties": {"sheetId": 7, "title": "Second", "sheetType": "GRID"}},
        )
        first = await self.create_sheet()
        second = await self.create_sheet(name="Other", settings=self.settings(sheetId=7))
        before = self.stored_settings(first["id"])
        self.file.name = "ZZ-RENAMED-FILE"
        self.file.sheets = [
            {"properties": {"sheetId": 0, "title": "ZZ-RENAMED-SHEET", "sheetType": "GRID"}},
            {"properties": {"sheetId": 7, "title": "Second", "sheetType": "GRID"}},
        ]
        await self._read_sheets()
        self.assertEqual(self._names(first["id"]), ("ZZ-RENAMED-FILE", "ZZ-RENAMED-SHEET"))
        self.assertEqual(self._names(second["id"]), ("ZZ-RENAMED-FILE", "Second"))
        # Nothing else of the notifier changed, and the list shows the names.
        self.assertEqual(self.stored_settings(first["id"]), {
            **before, "fileName": "ZZ-RENAMED-FILE", "sheetName": "ZZ-RENAMED-SHEET",
        })
        listed = await (await self.client.get(NOTIFIERS_PATH, headers=self.auth)).json()
        self.assertEqual(
            [notifier["settings"]["sheetName"] for notifier in listed["notifiers"]],
            ["ZZ-RENAMED-SHEET", "Second"],
        )

    async def test_sheet_that_is_gone_keeps_its_name(self) -> None:
        created = await self.create_sheet()
        sheet_name = self._names(created["id"])[1]
        self.file.name = "ZZ-RENAMED-FILE"
        self.file.sheets = [
            {"properties": {"sheetId": 7, "title": "Another", "sheetType": "GRID"}},
        ]
        await self._read_sheets()
        self.assertEqual(self._names(created["id"]), ("ZZ-RENAMED-FILE", sheet_name))

    async def test_notifiers_of_another_file_keep_their_names(self) -> None:
        created = await self.create_sheet()
        names = self._names(created["id"])
        other = self.account.add_file(_OTHER_FILE, name="ZZ-OTHER-FILE")
        self.account.picked.add(_OTHER_FILE)
        other.sheets = [
            {"properties": {"sheetId": 0, "title": "ZZ-OTHER-SHEET", "sheetType": "GRID"}},
        ]
        await self._read_sheets(_OTHER_FILE)
        self.assertEqual(self._names(created["id"]), names)

    async def test_unchanged_names_write_nothing(self) -> None:
        await self.create_sheet()
        with unittest.mock.patch(
            "integrations.google.account_notifiers.store_names_given_by_google",
        ) as store_names:
            await self._read_sheets()
        store_names.assert_not_called()


class TestTryingWaitingTradesNow(_SheetRoutesTestCase):
    """The answer to "try now" says what became of the try, when the queue shows it in time."""

    _QUEUE_STATUS = "relay_core.console.notifiers.queue_status"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.notifier_id: str = (await self.create_sheet())["id"]
        self.looks = 0
        self.forget_when_they_were_turned_on()

    def _queue_trades_that_failed(self, *, count: int = 1) -> DeliveryKey:
        key = self.queue_trades(self.notifier_id, count=count)
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_failure(
                key, error="HTTP 403", owner_detail="You can only view this file",
                next_attempt_at=int(time.time()) + 3600, try_round=0, now=1_800_000_000,
            )
        return key

    def _write_part(self, key: DeliveryKey) -> None:
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_part_written(
                key, 0, now=int(time.time()),
            )

    def _hold_for_a_server_failure(self, *, try_round: int) -> None:
        """Hold the notifier back as while the code cannot be run, or Google refuses the client."""
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_notifier_failure(
                self.notifier_id, hold_cause="server", try_round=try_round,
                now=int(time.time()),
            )

    def _fail_again(self, key: DeliveryKey) -> None:
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_failure(
                key, error="HTTP 403", owner_detail="You can only view this file",
                next_attempt_at=int(time.time()) + 60, try_round=1, now=1_800_000_060,
            )

    async def _try_now(
        self, *, worker_does: Any = None, at_look: int = 2, wait_s: float = 30.0,
    ) -> dict[str, Any]:
        """Ask for a try. *worker_does* runs just before the queue is read for the *at_look*-th time."""
        read_statuses = queue_status.read_queue_statuses_sync

        def read_after_the_worker(*args: Any, **options: Any) -> Any:
            self.looks += 1
            if worker_does is not None and self.looks == at_look:
                worker_does()
            return read_statuses(*args, **options)

        with unittest.mock.patch(
            f"{self._QUEUE_STATUS}.read_queue_statuses_sync", read_after_the_worker,
        ), unittest.mock.patch(f"{self._QUEUE_STATUS}._TRY_OUTCOME_WAIT_S", wait_s), unittest.mock.patch(
            f"{self._QUEUE_STATUS}._TRY_OUTCOME_LOOK_INTERVAL_S", 0.01,
        ):
            resp = await self.client.post(
                f"{NOTIFIERS_PATH}/{self.notifier_id}/try-waiting-trades", headers=self.auth,
            )
        self.assertEqual(resp.status, 200, await resp.text())
        view: dict[str, Any] = await resp.json()
        return view

    async def test_no_notifier_is_built_to_know_that_it_uses_the_queue(self) -> None:
        self._queue_trades_that_failed()
        with unittest.mock.patch.object(BaseNotifier, "__init__", return_value=None) as build:
            await self._try_now(wait_s=0.0)
        build.assert_not_called()

    async def test_trades_that_were_written_leave_no_problem(self) -> None:
        key = self._queue_trades_that_failed()
        view = await self._try_now(worker_does=lambda: self._write_part(key))
        self.assertEqual((view["lastProblem"], view["waitingTradeCount"]), (None, 0))
        # Once before the try, and once after it: nothing was waited for.
        self.assertEqual(self.looks, 2)

    async def test_answer_waits_for_the_worker(self) -> None:
        key = self._queue_trades_that_failed()
        view = await self._try_now(worker_does=lambda: self._write_part(key), at_look=5)
        self.assertEqual((view["lastProblem"], view["waitingTradeCount"]), (None, 0))
        self.assertEqual(self.looks, 5)

    async def test_try_that_failed_again_answers_with_the_new_problem(self) -> None:
        key = self._queue_trades_that_failed()
        view = await self._try_now(worker_does=lambda: self._fail_again(key), at_look=3)
        self.assertEqual(view["lastProblem"], {
            "message": "You can only view this file", "at": "2027-01-15T08:01:00Z",
        })
        self.assertEqual((view["waitingTradeCount"], self.looks), (1, 3))

    async def test_first_part_that_is_written_is_enough_to_answer(self) -> None:
        key = self._queue_trades_that_failed(count=30)
        view = await self._try_now(worker_does=lambda: self._write_part(key), at_look=3)
        self.assertEqual((view["waitingTradeCount"], self.looks), (5, 3))

    async def test_try_that_shows_nothing_in_time_answers_the_notifier_as_it_is(self) -> None:
        self._queue_trades_that_failed()
        view = await self._try_now(wait_s=0.05)
        self.assertEqual(view["lastProblem"], {
            "message": "You can only view this file", "at": "2027-01-15T08:00:00Z",
        })
        self.assertEqual(view["waitingTradeCount"], 1)
        self.assertGreater(self.looks, 2)

    async def test_end_of_a_server_problem_is_not_an_outcome(self) -> None:
        self.queue_trades(self.notifier_id)
        self._hold_for_a_server_failure(try_round=0)
        view = await self._try_now(wait_s=0.05)
        self.assertEqual((view["lastProblem"], view["waitingTradeCount"]), (None, 1))
        self.assertGreater(self.looks, 2)

    async def test_older_problem_behind_a_server_problem_is_not_an_outcome(self) -> None:
        self._queue_trades_that_failed()
        self._hold_for_a_server_failure(try_round=0)
        view = await self._try_now(wait_s=0.05)
        self.assertEqual(view["lastProblem"]["message"], "You can only view this file")
        self.assertGreater(self.looks, 2)

    async def test_outcome_after_a_server_problem_is_waited_for(self) -> None:
        key = self.queue_trades(self.notifier_id)
        self._hold_for_a_server_failure(try_round=0)
        view = await self._try_now(
            worker_does=lambda: self._hold_for_a_server_failure(try_round=0), at_look=4,
        )
        self.assertIn("administrator", view["lastProblem"]["message"])
        self.assertEqual(self.looks, 4)
        self.looks = 0
        view = await self._try_now(worker_does=lambda: self._write_part(key), at_look=4)
        self.assertEqual((view["lastProblem"], view["waitingTradeCount"]), (None, 0))
        self.assertEqual(self.looks, 4)

    async def test_nothing_that_waits_is_not_waited_for(self) -> None:
        key = self._queue_trades_that_failed()
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).end_delivery(
                key, error="Its time is up", reports_loss=True, now=int(time.time()),
            )
        view = await self._try_now()
        self.assertEqual(view["lastProblem"]["message"], "Its time is up")
        self.assertEqual((view["waitingTradeCount"], self.looks), (0, 2))

    async def test_limit_that_keeps_the_try_from_being_made_is_an_outcome(self) -> None:
        self._queue_trades_that_failed()

        def hold() -> None:
            with connect_deliveries_db() as conn:
                OwnedTradeQueue(conn, self.admin_owner_id).hold_for_wait(
                    self.notifier_id, cause="writes_per_minute", until=int(time.time()) + 40,
                    try_round=0, now=int(time.time()),
                )

        view = await self._try_now(worker_does=hold, at_look=3)
        self.assertEqual((view["limitWait"]["limit"], self.looks), ("writes_per_minute", 3))

    async def test_queue_that_cannot_be_read_is_not_waited_for(self) -> None:
        self._queue_trades_that_failed()
        with unittest.mock.patch(
            f"{self._QUEUE_STATUS}.connect_deliveries_db",
            side_effect=sqlite3.OperationalError("locked"),
        ):
            view = await self._try_now()
        self.assertEqual((view["lastProblem"], view["waitingTradeCount"]), (None, None))


class TestLastProblem(_SheetRoutesTestCase):
    async def _problem(self, notifier_id: str) -> Any:
        resp = await self.client.get(f"{NOTIFIERS_PATH}/{notifier_id}", headers=self.auth)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        one = (await resp.json())["lastProblem"]
        listed = await (await self.client.get(NOTIFIERS_PATH, headers=self.auth)).json()
        self.assertEqual([n["lastProblem"] for n in listed["notifiers"]], [one])
        return one

    async def test_owner_reads_the_whole_message(self) -> None:
        created = await self.create_sheet()
        key = self.queue_trades(created["id"])
        self.assertIsNone(await self._problem(created["id"]))
        self.forget_when_they_were_turned_on()
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_failure(
                key, error="HTTP 500", owner_detail="You can only view this file",
                next_attempt_at=0, try_round=0, now=1_800_000_000,
            )
        self.assertEqual(await self._problem(created["id"]), {
            "message": "You can only view this file", "at": "2027-01-15T08:00:00Z",
        })

    async def test_server_problem_names_no_detail(self) -> None:
        created = await self.create_sheet()
        self.forget_when_they_were_turned_on()
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_notifier_failure(
                created["id"], hold_cause="server", try_round=0, now=1_800_000_000,
            )
        self.assertIn("administrator", (await self._problem(created["id"]))["message"])

    def _fail(self, key: DeliveryKey, *, now: int) -> None:
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_failure(
                key, error="HTTP 500", owner_detail="You can only view this file",
                next_attempt_at=0, try_round=0, now=now,
            )

    async def test_problem_goes_when_the_notifier_is_turned_on(self) -> None:
        created = await self.create_sheet()
        key = self.queue_trades(created["id"])
        self.forget_when_they_were_turned_on()
        self._fail(key, now=int(time.time()) - 60)
        # Off or saved again, it is still what there is to fix.
        for changes in ({"enabled": False}, {"name": "Renamed"}):
            await self.patch(created["id"], **changes)
            self.assertIsNotNone(await self._problem(created["id"]))

        view = await (await self.patch(created["id"], enabled=True)).json()
        self.assertEqual((view["lastProblem"], view["waitingTradeCount"]), (None, 1))
        self.assertIsNone(await self._problem(created["id"]))

        # A failure in the very second of that start is a new one.
        self._fail(key, now=to_epoch(view["turnedOnAt"]))
        self.assertIsNotNone(await self._problem(created["id"]))

    async def test_server_problem_from_before_goes_too(self) -> None:
        created = await self.create_sheet()
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_notifier_failure(
                created["id"], hold_cause="server", try_round=0, now=int(time.time()) - 60,
            )
        self.assertIsNone(await self._problem(created["id"]))

    async def test_notifiers_still_load_when_the_deliveries_db_cannot_be_read(self) -> None:
        created = await self.create_sheet()
        with unittest.mock.patch(
            "relay_core.console.notifiers.queue_status.connect_deliveries_db",
            side_effect=sqlite3.OperationalError("locked"),
        ):
            self.assertIsNone(await self._problem(created["id"]))



class TestLastCodeError(_SheetRoutesTestCase):
    _DETAIL = CodeErrorDetail(
        "The code failed for the trade of ACME", "TypeError: ZZ-TEXT", 3,
        (CodeStackFrame("toPrice", 3), CodeStackFrame(None, 9)),
        (CodeLine(3, "  return ZZ.price;"),),
    )

    def _store(self, notifier_id: str, *, owner_id: OwnerId | None = None, now: int | None = None) -> None:
        with connect_deliveries_db() as conn:
            queue = OwnedTradeQueue(conn, owner_id or self.admin_owner_id)
            queue.record_code_error(
                notifier_id, self._DETAIL, now=int(time.time()) if now is None else now,
                try_round=queue.get_notifier_state(notifier_id).try_round,
            )

    async def _shown(self, notifier_id: str) -> Any:
        resp = await self.client.get(f"{NOTIFIERS_PATH}/{notifier_id}", headers=self.auth)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        return (await resp.json())["lastCodeError"]

    async def test_owner_reads_all_of_it(self) -> None:
        created = await self.create_sheet()
        self.assertIsNone(created["lastCodeError"])
        self.forget_when_they_were_turned_on()
        self._store(created["id"], now=1_800_000_000)
        self.assertEqual(await self._shown(created["id"]), {
            "whatFailed": "The code failed for the trade of ACME", "message": "TypeError: ZZ-TEXT",
            "line": 3, "at": "2027-01-15T08:00:00Z",
            "stack": [{"functionName": "toPrice", "line": 3}, {"functionName": None, "line": 9}],
            "codeLines": [{"line": 3, "text": "  return ZZ.price;"}],
        })

    async def test_error_of_another_user_is_not_shown(self) -> None:
        created = await self.create_sheet()
        self._store(created["id"], owner_id=OwnerId("f" * 32))
        self.assertIsNone(await self._shown(created["id"]))

    async def test_turning_the_saving_off_deletes_it_and_asks_nobody(self) -> None:
        created = await self.create_sheet()
        self._store(created["id"])
        resp = await self.patch(created["id"], name="Renamed")
        self.assertIsNotNone((await resp.json())["lastCodeError"])
        resp = await self.patch(created["id"], settings=self.settings(saveLastCodeError=False))
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertIsNone((await resp.json())["lastCodeError"])
        self.assertEqual((self.code_runs.runs, self.google.calls.total()), ([], 0))
        with connect_deliveries_db() as conn:
            self.assertIsNone(
                OwnedTradeQueue(conn, self.admin_owner_id).find_code_error(created["id"]),
            )
        # One that could not be deleted is not shown either.
        self._store(created["id"])
        self.assertIsNone(await self._shown(created["id"]))

    async def test_error_from_before_it_was_turned_on_is_not_shown(self) -> None:
        created = await self.create_sheet()
        self._store(created["id"], now=int(time.time()) - 60)
        self.assertIsNone(await self._shown(created["id"]))


class TestWaitingTradeCount(_SheetRoutesTestCase):
    async def _count(self, notifier_id: str) -> Any:
        resp = await self.client.get(f"{NOTIFIERS_PATH}/{notifier_id}", headers=self.auth)
        one = (await resp.json())["waitingTradeCount"]
        listed = await (await self.client.get(NOTIFIERS_PATH, headers=self.auth)).json()
        counts = {n["id"]: n["waitingTradeCount"] for n in listed["notifiers"]}
        self.assertEqual(counts[notifier_id], one)
        return one

    async def test_only_the_notifiers_own_trades_that_are_still_to_write(self) -> None:
        created = await self.create_sheet()
        other = await self.create_sheet(name="Other")
        key = self.queue_trades(created["id"], count=30)
        self.assertEqual((await self._count(created["id"]), await self._count(other["id"])), (30, 0))
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_part_written(key, 0, now=1)
        self.assertEqual(await self._count(created["id"]), 5)

    async def test_no_notifier_is_built_to_list_them_or_to_read_one(self) -> None:
        """An open console keeps asking for the list."""
        created = await self.create_sheet()
        self.queue_trades(created["id"], count=2)
        with unittest.mock.patch.object(BaseNotifier, "__init__", return_value=None) as build:
            self.assertEqual(await self._count(created["id"]), 2)
        build.assert_not_called()

    async def test_list_opens_the_deliveries_db_once_and_reads_the_queue_row_of_each_once(
        self,
    ) -> None:
        """An open console keeps asking for the list."""
        first, second = await self.create_sheet(), await self.create_sheet(name="Second")
        self.queue_trades(first["id"], count=2)
        with record_database_work() as work:
            resp = await self.client.get(NOTIFIERS_PATH, headers=self.auth)
        self.assertEqual(resp.status, 200, await resp.text())
        counts = {n["id"]: n["waitingTradeCount"] for n in (await resp.json())["notifiers"]}
        self.assertEqual(counts, {first["id"]: 2, second["id"]: 0})
        self.assertEqual(work.count_opened("deliveries.sqlite"), 1)
        # One for the session, one for the notifiers.
        self.assertEqual(work.count_opened("console.sqlite"), 2)
        for notifier_id in counts:
            self.assertEqual(len([
                statement for statement in work.find_statements("FROM trade_queue_notifiers")
                if notifier_id in statement
            ]), 1)

    async def test_unknown_when_the_deliveries_db_cannot_be_read(self) -> None:
        """For one notifier, and for the list, which opens the deliveries db itself."""
        created = await self.create_sheet()
        cannot_be_opened = sqlite3.OperationalError("locked")
        with unittest.mock.patch(
            "relay_core.console.notifiers.queue_status.connect_deliveries_db",
            side_effect=cannot_be_opened,
        ), unittest.mock.patch(
            "relay_core.console.notifiers.routes.connect_deliveries_db",
            side_effect=cannot_be_opened,
        ):
            self.assertIsNone(await self._count(created["id"]))


class TestLimitWait(_SheetRoutesTestCase):
    async def _limit_wait(self, notifier_id: str) -> Any:
        resp = await self.client.get(f"{NOTIFIERS_PATH}/{notifier_id}", headers=self.auth)
        one = (await resp.json())["limitWait"]
        listed = await (await self.client.get(NOTIFIERS_PATH, headers=self.auth)).json()
        waits = {n["id"]: n["limitWait"] for n in listed["notifiers"]}
        self.assertEqual(waits[notifier_id], one)
        return one

    def _hold(self, notifier_id: str, *, until: int, owner_id: OwnerId | None = None) -> None:
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, owner_id or self.admin_owner_id).hold_for_wait(
                notifier_id, cause="rows_per_hour", until=until, try_round=0,
                now=int(time.time()),
            )

    async def test_which_limit_and_until_when(self) -> None:
        created = await self.create_sheet()
        self.queue_trades(created["id"])
        self.assertIsNone(created["limitWait"])
        self._hold(created["id"], until=1_900_000_000)
        self.assertEqual(await self._limit_wait(created["id"]), {
            "limit": "rows_per_hour", "until": "2030-03-17T17:46:40Z",
        })

    async def test_none_without_trades_that_wait(self) -> None:
        created = await self.create_sheet()
        self._hold(created["id"], until=1_900_000_000)
        self.assertIsNone(await self._limit_wait(created["id"]))

    async def test_wait_of_another_user_is_not_shown(self) -> None:
        created = await self.create_sheet()
        self.queue_trades(created["id"])
        self._hold(
            created["id"], until=1_900_000_000,
            owner_id=self.add_user(USER_NAME, USER_PASSWORD),
        )
        self.assertIsNone(await self._limit_wait(created["id"]))


class TestPauseByRelayPort(_SheetRoutesTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.notifier_id: str = (await self.create_sheet())["id"]

    async def view(self) -> Any:
        resp = await self.client.get(f"{NOTIFIERS_PATH}/{self.notifier_id}", headers=self.auth)
        one = await resp.json()
        listed = await (await self.client.get(NOTIFIERS_PATH, headers=self.auth)).json()
        self.assertEqual(listed["notifiers"], [one])
        return one

    def turned_on_at(self) -> str | None:
        with connect(self.db_path) as conn:
            row = OwnedNotifiers(conn, self.admin_owner_id).get_notifier(self.notifier_id)
        return None if row is None else row.turned_on_at

    def pause_by_relayport(self) -> None:
        with connect(self.db_path) as conn:
            OwnedNotifiers(conn, self.admin_owner_id).pause_without_commit(
                self.notifier_id, RelayPortPause(paused_at="2027-01-07T14:20:00Z", after_days=7),
            )
            conn.commit()

    def fail_since(
        self, failing_since: int, *, warned_at: int | None, owner_id: OwnerId | None = None,
    ) -> None:
        with connect_deliveries_db() as conn:
            queue = OwnedTradeQueue(conn, owner_id or self.admin_owner_id)
            queue.record_counted_failure(self.notifier_id, try_round=0, now=failing_since)
            queue.set_pause_warning_due_since(self.notifier_id, warned_at)

    async def test_who_paused_it_is_told_apart(self) -> None:
        self.assertIsNone((await self.view())["pausedByRelayPort"])
        await self.patch(self.notifier_id, enabled=False)
        view = await self.view()
        self.assertEqual((view["enabled"], view["pausedByRelayPort"]), (False, None))
        await self.patch(self.notifier_id, enabled=True)
        self.pause_by_relayport()
        view = await self.view()
        self.assertEqual((view["enabled"], view["pausedByRelayPort"]), (
            False, {"at": "2027-01-07T14:20:00Z", "afterDays": 7},
        ))

    async def test_save_keeps_it_paused_with_its_reason(self) -> None:
        self.pause_by_relayport()
        for changes in ({"name": "Renamed"}, {"enabled": False}):
            resp = await self.patch(self.notifier_id, **changes)
            self.assertEqual(resp.status, 200, await resp.text())
            view = await self.view()
            self.assertFalse(view["enabled"])
            self.assertIsNotNone(view["pausedByRelayPort"])

    async def test_turning_it_on_ends_the_pause_and_starts_the_count_again(self) -> None:
        self.fail_since(1_700_000_000, warned_at=1_700_000_100)
        self.pause_by_relayport()
        before = int(time.time())
        resp = await self.patch(self.notifier_id, enabled=True)
        view = await resp.json()
        self.assertEqual(
            (view["enabled"], view["pausedByRelayPort"], view["pausesAt"]), (True, None, None),
        )
        self.assertGreaterEqual(to_epoch(self.turned_on_at() or ""), before)
        with connect_deliveries_db() as conn:
            state = OwnedTradeQueue(conn, self.admin_owner_id).get_notifier_state(self.notifier_id)
        self.assertIsNone(state.failing_since)
        self.assertEqual(len(self.relays["ibkr"].notifiers), 1)

    async def test_save_of_one_that_is_on_does_not_start_the_count_again(self) -> None:
        now = int(time.time())
        self.fail_since(now + 10, warned_at=None)
        turned_on_at = self.turned_on_at()
        await self.patch(self.notifier_id, name="Renamed", enabled=True)
        self.assertEqual(self.turned_on_at(), turned_on_at)
        with connect_deliveries_db() as conn:
            state = OwnedTradeQueue(conn, self.admin_owner_id).get_notifier_state(self.notifier_id)
        self.assertEqual((state.failing_since, state.last_counted_failure_at), (now + 10, None))

    async def test_when_it_will_be_paused_is_said_once_it_is_warned_about(self) -> None:
        now = int(time.time())
        since = now - 6 * 86400
        self.forget_when_they_were_turned_on()
        self.fail_since(since, warned_at=None)
        self.assertIsNone((await self.view())["pausesAt"])
        self.fail_since(now, warned_at=now)
        self.assertEqual(to_epoch((await self.view())["pausesAt"]), since + 7 * 86400)

        await self.patch(self.notifier_id, enabled=False)
        self.assertIsNone((await self.view())["pausesAt"])

    async def test_no_pause_is_announced_once_it_keeps_trades_for_longer(self) -> None:
        """The job forgets the warning within a minute, but the save is answered at once."""
        now = int(time.time())
        self.forget_when_they_were_turned_on()
        self.fail_since(now - 6 * 86400, warned_at=now)
        self.assertIsNotNone((await self.view())["pausesAt"])
        settings = {**(await self.view())["settings"], "keepUnsentDays": 30}
        del settings["fileName"], settings["sheetName"]
        resp = await self.patch(self.notifier_id, settings=settings)
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertIsNone((await self.view())["pausesAt"])

    async def test_failures_from_before_it_was_turned_on_and_a_paused_one_say_nothing(
        self,
    ) -> None:
        self.fail_since(1_700_000_000, warned_at=1_700_000_000 + 6 * 86400)
        self.assertIsNone((await self.view())["pausesAt"])

    async def test_failures_of_another_user_are_not_shown(self) -> None:
        since = int(time.time()) - 10 * 86400
        self.fail_since(since, warned_at=since, owner_id=self.add_user(USER_NAME, USER_PASSWORD))
        self.forget_when_they_were_turned_on()
        self.assertIsNone((await self.view())["pausesAt"])


class TestAvailableTypes(_SheetRoutesTestCase):
    async def _available_types(self) -> Any:
        resp = await self.client.get(NOTIFIERS_PATH, headers=self.auth)
        return (await resp.json())["availableTypes"]

    async def test_google_sheet_needs_a_google_client(self) -> None:
        self.assertEqual(await self._available_types(), ["webhook", "google_sheet"])
        # What a deployment without a client registers.
        register_sheet_access(GoogleSheetAccess(GoogleConnections(None)))
        self.assertEqual(await self._available_types(), ["webhook"])
        register_sheet_access(None)
        self.assertEqual(await self._available_types(), ["webhook"])


class TestSheetsOfAnotherUser(_SheetRoutesTestCase):
    """The user names the admin's account, file or notifier on every route."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.user_owner_id = self.add_user(USER_NAME, USER_PASSWORD)
        self.user = await self._login(USER_PASSWORD, USER_NAME)

    async def test_account_of_another_user_is_as_unknown_as_none(self) -> None:
        for connection_id in (self.connection_id, "0" * 32):
            body = self.body(settings=self.settings(connectionId=connection_id))
            resp = await self.post(body, auth=self.user)
            await self.assert_field_error(resp, "settings.connectionId", "not connected")
            resp = await self.post(body, path=f"{NOTIFIERS_PATH}/test", auth=self.user)
            result = await resp.json()
            self.assertEqual((resp.status, result["ok"]), (200, False))
            self.assertIn("not connected", result["detail"])
        self.assertEqual(
            (self._stored_count(), self.google.calls.total(), self.file.rows), (0, 0, {}),
        )

    async def test_own_notifier_cannot_take_another_users_account(self) -> None:
        own_id = await self.connect_account(self.user)
        resp = await self.post(
            self.body(settings=self.settings(connectionId=own_id)), auth=self.user,
        )
        self.assertEqual(resp.status, 201, await resp.text())
        path = f"{NOTIFIERS_PATH}/{(await resp.json())['id']}"
        self.google.calls.clear()
        body = {"type": "google_sheet", "settings": self.settings()}
        resp = await self.client.patch(path, json=body, headers=self.user)
        await self.assert_field_error(resp, "settings.connectionId", "not connected")
        resp = await self.client.post(f"{path}/test", json=body, headers=self.user)
        self.assertFalse((await resp.json())["ok"])
        self.assertEqual((self.google.calls.total(), self.file.rows), (0, {}))

    async def test_notifiers_of_one_user_are_not_named_to_the_other(self) -> None:
        """Both connected the same Google account."""
        await self.create_sheet(name="Of the admin")
        own_id = await self.connect_account(self.user)
        # No save allows it. A stored one would still not be told to the admin.
        with connect(self.db_path) as conn:
            OwnedNotifiers(conn, self.user_owner_id).insert_notifier(row_from_record(make_record(
                "s9", owner_id=self.user_owner_id, connection_id=self.connection_id,
                file_id=_OTHER_FILE,
            )))
        (users_view,) = await self.list_connections(self.user)
        self.assertEqual(users_view["notifiers"], [])
        (admins_view,) = await self.list_connections(self.auth)
        self.assertEqual([n["name"] for n in admins_view["notifiers"]], ["Of the admin"])
        address = await self.start(
            self.auth, {"purpose": "reconnect", "connectionId": self.connection_id},
        )
        self.assertEqual(parse_qs(urlsplit(address).query)["file_ids"], [FILE_ID])
        address = await self.start(self.user, {"purpose": "reconnect", "connectionId": own_id})
        self.assertNotIn("file_ids", address)
        resp = await self.complete(self.user, self.google.sign_in(address, self.account))
        result = await resp.json()
        self.assertEqual((result["connection"]["notifiers"], result["fileProblems"]), ([], []))

    async def test_file_only_another_account_was_given(self) -> None:
        other = self.google.add_account("other@google.example.com")
        other.add_file(_OTHER_FILE)
        own_id = await self.connect_account_with(other)
        resp = await self.post(
            self.body(settings=self.settings(connectionId=own_id)), auth=self.user,
        )
        await self.assert_refused(resp, 400, "cannot open this file")

    async def connect_account_with(self, account: Any) -> str:
        back = await self.go_to_google(self.user, account, file_id=_OTHER_FILE)
        resp = await self.complete(self.user, back)
        self.assertEqual(resp.status, 200, await resp.text())
        connection_id: str = (await resp.json())["connection"]["id"]
        return connection_id

    async def test_notifier_of_another_user_is_not_found_before_anything_is_checked(self) -> None:
        created = await self.create_sheet()
        path = f"{NOTIFIERS_PATH}/{created['id']}"
        body = {"type": "google_sheet", "settings": self.settings(sandboxCode=_OTHER_CODE)}
        for method, route, sent in (
            ("GET", path, None), ("PATCH", path, body), ("DELETE", path, None),
            ("POST", f"{path}/test", None), ("POST", f"{path}/test", body),
        ):
            with self.subTest(f"{method} {route}"):
                resp = await self.client.request(method, route, json=sent, headers=self.user)
                self.assertEqual(
                    (resp.status, await resp.json()), (404, {"error": "Notifier not found"}),
                )
        self.assertEqual((self.code_runs.runs, self.google.calls.total()), ([], 0))
        listed = await (await self.client.get(NOTIFIERS_PATH, headers=self.user)).text()
        for private in (CODE, FILE_ID, "Trades 2026", self.connection_id):
            self.assertNotIn(json.dumps(private)[1:-1], listed)
        self.assertEqual(self._stored_count(), 1)

    async def test_limits_of_one_user_leave_the_other_alone(self) -> None:
        for number in range(MAX_FILE_CHECKS_PER_MINUTE):
            created = await self.post(self.body(name=f"Journal {number}"))
            self.assertEqual(created.status, 201)
        self.assertEqual((await self.post(self.body(name="One more"))).status, 429)
        own_id = await self.connect_account(self.user)
        resp = await self.post(
            self.body(settings=self.settings(connectionId=own_id)), auth=self.user,
        )
        self.assertEqual(resp.status, 201, await resp.text())


class TestNothingPrivateIsLogged(_SheetRoutesTestCase):
    async def test_of_a_save_that_fails_and_one_that_succeeds(self) -> None:
        with self.assertLogs(level="DEBUG") as logs:
            self.code_runs.errors = [UserCodeError("ZZ-TEXT", 1, "syntax_error")]
            await self.post(self.body())
            self.google.answer("sheets", httpx.ReadTimeout("ZZ-TEXT"))
            await self.post(self.body())
            self.google.before.clear()
            created = await self.create_sheet()
            await self.client.post(f"{NOTIFIERS_PATH}/{created['id']}/test", headers=self.auth)
        ours = [line for line in logs.output if ":httpx:" not in line and ":httpcore" not in line]
        self.assertTrue(ours)
        for line in ours:
            for private in (
                "ZZ-", CODE, FILE_ID, "Trades 2026", "Sheet1", EMAIL, *self.google.issued_secrets,
            ):
                self.assertNotIn(private, line)

    async def test_deployment_without_google_can_still_list_and_delete(self) -> None:
        created = await self.create_sheet()
        register_sheet_access(None)
        await self.assert_refused(await self.post(self.body(name="Another")), 409, "not set up")
        self.assertEqual((await self.client.get(NOTIFIERS_PATH, headers=self.auth)).status, 200)
        self.assertEqual((await self.patch(created["id"], enabled=False)).status, 200)
        resp = await self.client.delete(f"{NOTIFIERS_PATH}/{created['id']}", headers=self.auth)
        self.assertEqual(resp.status, 204)


# The tests of the imported base class run in its own module.
del GoogleRoutesTestCase
