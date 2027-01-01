"""Unit tests for the Google endpoints, against a fake Google."""

import asyncio
import logging
import threading
import time
import unittest.mock
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from aiohttp import ClientResponse

from integrations.google.connections import GoogleConnections, SignInCode
from integrations.google.console import routes
from integrations.google.console.error_mapping import SIGN_IN_NOT_VALID
from integrations.google.console.pending_sign_ins import SIGN_IN_LIFETIME_S
from integrations.google.integration import build_google_integration
from integrations.google.test_support import (
    CLIENT,
    RETURN_ADDRESS,
    FakeAccount,
    FakeGoogle,
    GoogleReturn,
    sheets_error,
    use_fake_google,
)
from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.google_calls import MAX_FILE_CHECKS_PER_MINUTE, MAX_FILE_LISTS_PER_MINUTE
from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.console.test_support import CSRF_HEADERS, SESSION_PATH, ConsoleTestCase
from relay_core.console_db.connection import connect
from relay_core.console_db.google_connections import OwnedGoogleConnections
from relay_core.deliveries.trade_queue.test_support import record_database_work
from relay_core.integration import Integration
from relay_core.main import hide_request_urls_in_logs

GOOGLE_PATH = f"{CONSOLE_API_PREFIX}/google"
SIGN_IN_PATH = f"{GOOGLE_PATH}/sign-in"
COMPLETE_PATH = f"{SIGN_IN_PATH}/complete"
CONNECTIONS_PATH = f"{GOOGLE_PATH}/connections"
FILES_PATH = f"{GOOGLE_PATH}/files"

FILE_ID = "file-id-0123456789"
EMAIL = "person@google.example.com"

_CHOOSE = {"purpose": "choose_spreadsheet"}


class GoogleRoutesTestCase(ConsoleTestCase):
    """A deployment with a Google client, and a Google account with a spreadsheet."""

    extra_env = {  # noqa: RUF012 — read-only class-level test config
        "GOOGLE_OAUTH_CLIENT_ID": CLIENT.client_id,
        "GOOGLE_OAUTH_CLIENT_SECRET": CLIENT.client_secret,
        "CONSOLE_PUBLIC_URL": RETURN_ADDRESS.removesuffix("/console/google/return"),
    }

    async def asyncSetUp(self) -> None:
        self.google = FakeGoogle()
        fake = use_fake_google(self.google)
        fake.__enter__()
        self.addCleanup(fake.__exit__, None, None, None)
        self.send_alert = unittest.mock.MagicMock(return_value="sent")
        for target in (
            "integrations.google.connections.send_alert",
            "relay_core.deliveries.trade_queue.alerts.send_alert",
        ):
            alert_patcher = unittest.mock.patch(target, self.send_alert)
            alert_patcher.start()
            self.addCleanup(alert_patcher.stop)
        self.account = self.google.add_account(EMAIL)
        self.file = self.account.add_file(FILE_ID)
        await super().asyncSetUp()

    def make_integrations(self) -> list[Integration]:
        return [build_google_integration()]

    async def start(self, auth: dict[str, str], body: dict[str, Any] | None = None) -> str:
        """Start a sign-in and return Google's address."""
        resp = await self.client.post(SIGN_IN_PATH, json=body or _CHOOSE, headers=auth)
        self.assertEqual(resp.status, 200, await resp.text())
        address: str = (await resp.json())["address"]
        return address

    async def complete(self, auth: dict[str, str], back: GoogleReturn) -> ClientResponse:
        body = {"state": back.state, "code": back.code}
        if back.file_id is not None:
            body["fileId"] = back.file_id
        return await self.client.post(COMPLETE_PATH, json=body, headers=auth)

    async def go_to_google(
        self, auth: dict[str, str], account: FakeAccount | None = None,
        file_id: str | None = FILE_ID, *, is_scope_ticked: bool = True,
    ) -> GoogleReturn:
        return self.google.sign_in(
            await self.start(auth), account or self.account, file_id=file_id,
            is_scope_ticked=is_scope_ticked,
        )

    async def connect_account(
        self, auth: dict[str, str], account: FakeAccount | None = None,
    ) -> str:
        """Sign in, pick the spreadsheet, and return the connection's id."""
        resp = await self.complete(auth, await self.go_to_google(auth, account))
        self.assertEqual(resp.status, 200, await resp.text())
        connection_id: str = (await resp.json())["connection"]["id"]
        return connection_id

    async def list_connections(self, auth: dict[str, str]) -> list[dict[str, Any]]:
        resp = await self.client.get(CONNECTIONS_PATH, headers=auth)
        self.assertEqual(resp.status, 200, await resp.text())
        connections: list[dict[str, Any]] = (await resp.json())["connections"]
        return connections

    async def assert_refused(self, resp: ClientResponse, status: int, message: str) -> None:
        self.assertEqual(resp.status, status, await resp.text())
        self.assertIn(message, (await resp.json())["error"])
        self.assertEqual(resp.headers["Cache-Control"], "no-store")


class TestSignIn(GoogleRoutesTestCase):
    async def test_choosing_a_spreadsheet_connects_the_account(self) -> None:
        auth = await self._login()
        resp = await self.complete(auth, await self.go_to_google(auth))
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        result = await resp.json()
        self.assertEqual(result["spreadsheet"], {"id": FILE_ID, "name": "Trades 2026"})
        self.assertEqual(result["connection"]["email"], EMAIL)
        self.assertIsNone(result["connection"]["endedAt"])
        self.assertEqual(await self.list_connections(auth), [result["connection"]])

    async def test_list_reads_the_accounts_and_their_notifiers_on_one_connection(self) -> None:
        """An open console keeps asking for the list."""
        auth = await self._login()
        connection_id = await self.connect_account(auth)
        with record_database_work() as work:
            (connection,) = await self.list_connections(auth)
        self.assertEqual(connection["id"], connection_id)
        # One for the session, one for the list.
        self.assertEqual(work.count_opened("console.sqlite"), 2)

    async def test_attempt_is_named_by_the_start_of_its_state(self) -> None:
        auth = await self._login()
        started = await (await self.client.post(SIGN_IN_PATH, json=_CHOOSE, headers=auth)).json()
        (state,) = parse_qs(urlsplit(started["address"]).query)["state"]
        self.assertEqual(state.split(".")[0], started["attemptId"])
        self.assertNotIn(state, (started["attemptId"], started["expiresAt"]))

    async def test_address_has_the_return_address_and_no_account(self) -> None:
        parameters = parse_qs(urlsplit(await self.start(await self._login())).query)
        self.assertEqual(parameters["redirect_uri"], [RETURN_ADDRESS])
        self.assertNotIn("login_hint", parameters)

    async def test_known_account_is_proposed(self) -> None:
        auth = await self._login()
        connection_id = await self.connect_account(auth)
        address = await self.start(auth, {**_CHOOSE, "connectionId": connection_id})
        parameters = parse_qs(urlsplit(address).query)
        self.assertEqual(parameters["login_hint"], [EMAIL])
        self.assertIn("trigger_onepick", parameters)

    async def test_invalid_requests(self) -> None:
        auth = await self._login()
        for body in ({}, {"purpose": "other"}, {"purpose": "reconnect"},
                     {**_CHOOSE, "returnAddress": "https://elsewhere.example.com"}):
            resp = await self.client.post(SIGN_IN_PATH, json=body, headers=auth)
            self.assertEqual(resp.status, 400, body)
        resp = await self.client.post(
            SIGN_IN_PATH, json={"purpose": "reconnect", "connectionId": "missing"}, headers=auth,
        )
        await self.assert_refused(resp, 404, "not found")

    async def test_needs_a_session_and_the_csrf_header(self) -> None:
        auth = await self._login()
        resp = await self.client.post(SIGN_IN_PATH, json=_CHOOSE, headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 401)
        resp = await self.client.post(
            SIGN_IN_PATH, json=_CHOOSE, headers={"Cookie": auth["Cookie"]},
        )
        self.assertEqual(resp.status, 403)

    async def test_limited_for_each_user(self) -> None:
        self.add_user("user@example.com", "another-long-password")
        admin = await self._login()
        user = await self._login("another-long-password", "user@example.com")
        for _ in range(routes.MAX_SIGN_INS_PER_HOUR):
            await self.start(admin)
        # Another session of the same user shares the limit.
        for auth in (admin, await self._login()):
            resp = await self.client.post(SIGN_IN_PATH, json=_CHOOSE, headers=auth)
            await self.assert_refused(resp, 429, "Too many")
            self.assertGreater(int(resp.headers["Retry-After"]), 3500)
        await self.start(user)


class TestCompleteSignIn(GoogleRoutesTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.auth = await self._login()

    async def assert_nothing_stored(self) -> None:
        self.assertEqual(await self.list_connections(self.auth), [])
        self.assertEqual(self.google.calls["revoke"], 0)

    async def _assert_state_refused(self, auth: dict[str, str], back: GoogleReturn) -> None:
        await self.assert_refused(await self.complete(auth, back), 400, SIGN_IN_NOT_VALID)

    async def test_state_that_is_missing_or_unknown(self) -> None:
        back = await self.go_to_google(self.auth)
        resp = await self.client.post(
            COMPLETE_PATH, json={"code": back.code, "fileId": FILE_ID}, headers=self.auth,
        )
        self.assertEqual(resp.status, 400)
        await self._assert_state_refused(self.auth, GoogleReturn("x" * 43, back.code, FILE_ID))
        # The code was not spent on them.
        self.assertEqual(self.google.calls["exchange"], 0)
        await self.assert_nothing_stored()

    async def test_state_that_expired(self) -> None:
        back = await self.go_to_google(self.auth)
        with unittest.mock.patch(
            "integrations.google.console.routes.time.monotonic",
            return_value=time.monotonic() + SIGN_IN_LIFETIME_S,
        ):
            await self._assert_state_refused(self.auth, back)
        await self.assert_nothing_stored()

    async def test_state_that_was_used(self) -> None:
        back = await self.go_to_google(self.auth)
        self.assertEqual((await self.complete(self.auth, back)).status, 200)
        await self._assert_state_refused(self.auth, back)
        # A new code does not make it valid again.
        code = (await self.go_to_google(self.auth)).code
        await self._assert_state_refused(self.auth, GoogleReturn(back.state, code, FILE_ID))
        self.assertEqual(self.google.calls["exchange"], 1)

    async def test_state_used_twice_at_once(self) -> None:
        back = await self.go_to_google(self.auth)
        both = await asyncio.gather(*(self.complete(self.auth, back) for _ in range(2)))
        self.assertEqual(sorted(resp.status for resp in both), [200, 400])
        self.assertEqual(self.google.calls["exchange"], 1)

    async def test_state_of_another_session_of_the_same_user(self) -> None:
        back = await self.go_to_google(self.auth)
        await self._assert_state_refused(await self._login(), back)
        await self.assert_nothing_stored()

    async def test_state_after_signing_out(self) -> None:
        back = await self.go_to_google(self.auth)
        await self.client.delete(SESSION_PATH, headers=self.auth)
        self.assertEqual((await self.complete(self.auth, back)).status, 401)
        self.auth = await self._login()
        await self._assert_state_refused(self.auth, back)

    async def test_state_of_another_user(self) -> None:
        """An attacker's Google account must not end up with someone else."""
        self.add_user("user@example.com", "another-long-password")
        attacker = await self._login("another-long-password", "user@example.com")
        back = await self.go_to_google(attacker)
        await self._assert_state_refused(self.auth, back)
        await self.assert_nothing_stored()

    async def test_stolen_code_with_the_thiefs_own_state(self) -> None:
        """PKCE: the code belongs to the sign-in it was asked by."""
        self.add_user("user@example.com", "another-long-password")
        thief = await self._login("another-long-password", "user@example.com")
        victims = await self.go_to_google(self.auth)
        thiefs = await self.go_to_google(thief)
        await self._assert_state_refused(
            thief, GoogleReturn(thiefs.state, victims.code, FILE_ID),
        )
        self.assertEqual(await self.list_connections(thief), [])

    async def test_unticked_scope(self) -> None:
        back = await self.go_to_google(self.auth, is_scope_ticked=False)
        await self.assert_refused(await self.complete(self.auth, back), 400, "permission")
        await self.assert_nothing_stored()

    async def test_no_file(self) -> None:
        back = await self.go_to_google(self.auth, file_id=None)
        await self.assert_refused(await self.complete(self.auth, back), 400, "No Google Sheet")
        await self.assert_nothing_stored()

    async def test_files_that_are_refused(self) -> None:
        for name, value, message in (
            ("mime_type", "application/vnd.google-apps.document", "not a Google Sheet"),
            ("trashed", True, "in the bin"),
            ("can_edit", False, "only view"),
        ):
            with self.subTest(name=name):
                before = getattr(self.file, name)
                setattr(self.file, name, value)
                back = await self.go_to_google(self.auth)
                await self.assert_refused(await self.complete(self.auth, back), 400, message)
                setattr(self.file, name, before)
        await self.assert_nothing_stored()

    async def test_file_that_was_never_picked(self) -> None:
        """The id comes from the browser: a user can send any."""
        self.account.add_file("another-file-id")
        back = await self.go_to_google(self.auth)
        resp = await self.complete(
            self.auth, GoogleReturn(back.state, back.code, "another-file-id"),
        )
        await self.assert_refused(resp, 400, "not chosen")
        await self.assert_nothing_stored()

    async def test_google_failures(self) -> None:
        cases: list[tuple[str, httpx.Response | Exception, int]] = [
            ("exchange", httpx.Response(400, json={"error": "invalid_grant"}), 400),
            ("exchange", httpx.Response(401, json={"error": "invalid_client"}), 502),
            ("exchange", httpx.Response(503), 502),
            ("exchange", httpx.ReadTimeout("slow"), 502),
            ("about", httpx.Response(500), 502),
            ("file", httpx.ConnectError("down"), 502),
        ]
        for endpoint, answer, status in cases:
            with self.subTest(endpoint=endpoint, answer=repr(answer)):
                back = await self.go_to_google(self.auth)
                self.google.answer(endpoint, answer)
                await self.assert_refused(await self.complete(self.auth, back), status, "")
                del self.google.before[endpoint]
        self.send_alert.assert_called_once()
        await self.assert_nothing_stored()

    async def test_fourth_account(self) -> None:
        for number in range(3):
            account = self.google.add_account(f"{number}@example.com")
            account.add_file(FILE_ID)
            await self.connect_account(self.auth, account)
        back = await self.go_to_google(self.auth)
        await self.assert_refused(await self.complete(self.auth, back), 409, "already have 3")
        self.assertEqual(len(await self.list_connections(self.auth)), 3)

    async def test_disconnected_during_the_sign_in(self) -> None:
        connection_id = await self.connect_account(self.auth)
        back = await self.go_to_google(self.auth)
        resp = await self.client.delete(f"{CONNECTIONS_PATH}/{connection_id}", headers=self.auth)
        self.assertEqual(resp.status, 204)
        await self._assert_state_refused(self.auth, back)
        self.assertEqual(await self.list_connections(self.auth), [])

    async def test_disconnect_of_another_user_during_the_sign_in_is_not_told(self) -> None:
        """The answer is the one of a ``state`` that was never given."""
        self.add_user("user@example.com", "another-long-password")
        user = await self._login("another-long-password", "user@example.com")
        connection_id = await self.connect_account(self.auth)
        back = await self.go_to_google(user)
        resp = await self.client.delete(f"{CONNECTIONS_PATH}/{connection_id}", headers=self.auth)
        self.assertEqual(resp.status, 204)
        overlapped = await self.complete(user, back)
        unknown = await self.complete(user, GoogleReturn("x" * 43, back.code, FILE_ID))
        self.assertEqual(
            (overlapped.status, await overlapped.text()), (unknown.status, await unknown.text()),
        )
        self.assertEqual(overlapped.status, 400)
        self.assertEqual(await self.list_connections(user), [])

    async def test_user_deleted_during_the_sign_in(self) -> None:
        back = await self.go_to_google(self.auth)

        def delete_user() -> None:
            with connect(self.db_path) as conn:
                conn.execute("DELETE FROM users WHERE id = ?", (self.admin_owner_id,))
                conn.commit()

        self.google.before["file"] = delete_user
        await self.assert_refused(await self.complete(self.auth, back), 401, "Not signed in")
        with connect(self.db_path) as conn:
            (stored,) = conn.execute("SELECT COUNT(*) FROM google_connections").fetchone()
        self.assertEqual(stored, 0)

    async def test_no_place_for_the_call_leaves_the_state_valid(self) -> None:
        back = await self.go_to_google(self.auth)
        calls = self.app[CONSOLE_STATE_KEY].google_calls
        may_end = threading.Event()
        self.addCleanup(may_end.set)
        running = [
            calls.start(self.admin_owner_id, may_end.wait, 5)
            for _ in range(calls._max_per_owner)
        ]
        await self.assert_refused(await self.complete(self.auth, back), 429, "Too many requests")
        may_end.set()
        await asyncio.gather(*running)
        self.assertEqual((await self.complete(self.auth, back)).status, 200)


class TestReconnect(GoogleRoutesTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.auth = await self._login()
        self.connection_id = await self.connect_account(self.auth)

    async def _reconnect(self, account: FakeAccount) -> ClientResponse:
        address = await self.start(
            self.auth, {"purpose": "reconnect", "connectionId": self.connection_id},
        )
        self.assertNotIn("trigger_onepick", address)
        self.assertIn("login_hint", address)
        return await self.complete(self.auth, self.google.sign_in(address, account))

    async def test_repairs_a_connection_google_ended(self) -> None:
        self.google.end_access(self.account)
        resp = await self.client.post(
            f"{CONNECTIONS_PATH}/{self.connection_id}/files/get-sheets",
            json={"fileId": FILE_ID}, headers=self.auth,
        )
        await self.assert_refused(resp, 409, "Reconnect it")
        (connection,) = await self.list_connections(self.auth)
        self.assertIsNotNone(connection["endedAt"])

        resp = await self._reconnect(self.account)
        self.assertEqual(resp.status, 200, await resp.text())
        result = await resp.json()
        self.assertEqual(result["connection"]["id"], self.connection_id)
        self.assertIsNone(result["connection"]["endedAt"])
        self.assertIsNone(result["spreadsheet"])
        self.assertEqual((result["connection"]["notifiers"], result["fileProblems"]), ([], []))

    async def test_another_account(self) -> None:
        other = self.google.add_account("other@example.com")
        await self.assert_refused(await self._reconnect(other), 400, "another Google account")
        self.assertEqual(
            [connection["email"] for connection in await self.list_connections(self.auth)],
            [EMAIL],
        )


class TestDisconnect(GoogleRoutesTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.auth = await self._login()

    async def _disconnect(self, auth: dict[str, str], connection_id: str) -> ClientResponse:
        return await self.client.delete(f"{CONNECTIONS_PATH}/{connection_id}", headers=auth)

    async def test_once(self) -> None:
        connection_id = await self.connect_account(self.auth)
        self.assertEqual((await self._disconnect(self.auth, connection_id)).status, 204)
        self.assertEqual(await self.list_connections(self.auth), [])
        await self.assert_refused(
            await self._disconnect(self.auth, connection_id), 404, "not found",
        )

    async def test_answer_does_not_wait_for_google(self) -> None:
        connection_id = await self.connect_account(self.auth)
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)

        def wait() -> None:
            may_answer.wait(5)

        self.google.before["revoke"] = wait
        resp = await asyncio.wait_for(self._disconnect(self.auth, connection_id), 3)
        self.assertEqual(resp.status, 204)
        self.assertEqual(self.google.revoked, [])

    async def test_user_with_the_same_account_keeps_access(self) -> None:
        self.add_user("user@example.com", "another-long-password")
        user = await self._login("another-long-password", "user@example.com")
        admins, users = await self.connect_account(self.auth), await self.connect_account(user)
        self.assertEqual((await self._disconnect(self.auth, admins)).status, 204)
        self.assertEqual(self.google.calls["revoke"], 0)
        resp = await self.client.post(
            f"{CONNECTIONS_PATH}/{users}/files/get-sheets", json={"fileId": FILE_ID}, headers=user,
        )
        self.assertEqual(resp.status, 200, await resp.text())

    async def test_failure_after_the_answer_is_logged(self) -> None:
        connection_id = await self.connect_account(self.auth)

        def fail() -> None:
            raise RuntimeError("unexpected")

        self.google.before["revoke"] = fail
        with self.assertLogs("console.google.routes", logging.ERROR) as logs:
            resp = await self._disconnect(self.auth, connection_id)
            for _ in range(200):
                if logs.records:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual(resp.status, 204)
        self.assertEqual(await self.list_connections(self.auth), [])
        (record,) = logs.records
        self.assertIn("after the row was deleted", record.getMessage())
        self.assertIsNotNone(record.exc_info)


class TestListFiles(GoogleRoutesTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.auth = await self._login()

    async def _list_files(self) -> list[dict[str, Any]]:
        resp = await self.client.get(FILES_PATH, headers=self.auth)
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        accounts: list[dict[str, Any]] = (await resp.json())["accounts"]
        return accounts

    async def _connect_second_account(self) -> str:
        second = self.google.add_account("second@example.com")
        second.add_file(FILE_ID, name="Second journal")
        return await self.connect_account(self.auth, second)

    async def test_without_an_account(self) -> None:
        self.assertEqual(await self._list_files(), [])
        self.assertEqual(self.google.calls.total(), 0)

    async def test_files_of_every_account(self) -> None:
        first = await self.connect_account(self.auth)
        second = await self._connect_second_account()
        self.account.add_file("view-only-0123456", name="Read me", can_edit=False)
        self.account.add_file("binned-0123456", trashed=True)
        self.account.add_file("document-0123456", mime_type="application/pdf")
        self.account.add_file("never-picked-0123456")
        self.account.picked |= {"view-only-0123456", "binned-0123456", "document-0123456"}
        self.assertEqual(await self._list_files(), [
            {
                "connectionId": first, "email": EMAIL, "isComplete": True, "error": None,
                "files": [
                    {"id": FILE_ID, "name": "Trades 2026", "isViewOnly": False},
                    {"id": "view-only-0123456", "name": "Read me", "isViewOnly": True},
                ],
            },
            {
                "connectionId": second, "email": "second@example.com", "isComplete": True,
                "error": None,
                "files": [{"id": FILE_ID, "name": "Second journal", "isViewOnly": False}],
            },
        ])

    async def test_an_account_that_fails_does_not_hide_the_others(self) -> None:
        first = await self.connect_account(self.auth)
        second = await self._connect_second_account()
        self.google.end_access(self.account)
        ended, works = await self._list_files()
        self.assertEqual((ended["connectionId"], ended["files"]), (first, []))
        self.assertIn("Reconnect it", ended["error"])
        self.assertEqual((works["connectionId"], len(works["files"])), (second, 1))
        # Its end was recorded: it is not asked for again.
        self.assertEqual([item["connectionId"] for item in await self._list_files()], [second])

    async def test_google_down(self) -> None:
        await self.connect_account(self.auth)
        self.google.answer("files", httpx.Response(503))
        (account,) = await self._list_files()
        self.assertEqual((account["files"], account["isComplete"]), ([], False))
        self.assertIn("Try again later", account["error"])

    async def test_accounts_left_when_the_time_is_up_are_not_asked(self) -> None:
        await self.connect_account(self.auth)
        with unittest.mock.patch("integrations.google.console.file_list._FILE_LIST_LIMIT_S", 0.0):
            (account,) = await self._list_files()
        self.assertIn("Try again later", account["error"])
        self.assertEqual(self.google.calls["files"], 0)

    async def test_limited(self) -> None:
        for _ in range(MAX_FILE_LISTS_PER_MINUTE):
            await self._list_files()
        resp = await self.client.get(FILES_PATH, headers=self.auth)
        await self.assert_refused(resp, 429, "Too many requests")


class TestGetSheets(GoogleRoutesTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.auth = await self._login()
        self.connection_id = await self.connect_account(self.auth)

    async def _get_sheets(self, file_id: str = FILE_ID, connection_id: str = "") -> ClientResponse:
        return await self.client.post(
            f"{CONNECTIONS_PATH}/{connection_id or self.connection_id}/files/get-sheets",
            json={"fileId": file_id}, headers=self.auth,
        )

    async def test_sheets(self) -> None:
        self.file.sheets.append({
            "properties": {"sheetId": 7, "title": "Old", "sheetType": "GRID", "hidden": True},
            "protectedRanges": [{"range": {"sheetId": 7}}],
        })
        resp = await self._get_sheets()
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertEqual(await resp.json(), {
            "spreadsheet": {"id": FILE_ID, "name": "Trades 2026"},
            "sheets": [
                {"id": 0, "title": "Sheet1", "isHidden": False, "isProtected": False},
                {"id": 7, "title": "Old", "isHidden": True, "isProtected": True},
            ],
        })

    async def test_refused_file_missing_connection_and_google_down(self) -> None:
        await self.assert_refused(await self._get_sheets("../../about?x="), 400, "cannot open")
        await self.assert_refused(await self._get_sheets(connection_id="none"), 404, "not found")
        self.google.answer("sheets", httpx.Response(503))
        await self.assert_refused(await self._get_sheets(), 502, "Try again later")
        self.send_alert.assert_not_called()

    async def test_too_many_requests_at_google_are_told_to_the_host(self) -> None:
        self.google.answer("sheets", sheets_error(429, "RESOURCE_EXHAUSTED"))
        resp = await self._get_sheets()
        await self.assert_refused(resp, 429, "Try again in a minute")
        self.assertEqual(resp.headers["Retry-After"], "60")
        self.send_alert.assert_called_once()
        self.assertEqual(self.send_alert.call_args.kwargs["key"], "google-too-many-requests")

    async def test_email_that_cannot_be_sent_leaves_the_answer_as_it_is(self) -> None:
        self.send_alert.return_value = "failed"
        self.google.answer("sheets", sheets_error(429, "RESOURCE_EXHAUSTED"))
        resp = await self._get_sheets()
        await self.assert_refused(resp, 429, "Try again in a minute")
        self.assertEqual(resp.headers["Retry-After"], "60")

    async def test_limited(self) -> None:
        for _ in range(MAX_FILE_CHECKS_PER_MINUTE):
            self.assertEqual((await self._get_sheets()).status, 200)
        await self.assert_refused(await self._get_sheets(), 429, "Too many requests")
        # Listing and disconnecting are not concerned.
        self.assertEqual(len(await self.list_connections(self.auth)), 1)


class TestWithoutAGoogleClient(GoogleRoutesTestCase):
    extra_env = {  # noqa: RUF012 — read-only class-level test config
        "GOOGLE_OAUTH_CLIENT_ID": "", "GOOGLE_OAUTH_CLIENT_SECRET": "", "CONSOLE_PUBLIC_URL": "",
    }

    async def test_accounts_can_be_listed_and_disconnected_only(self) -> None:
        auth = await self._login()
        with use_fake_google(self.google):
            # Connected while the deployment still had a client.
            code = self.google.issue_code_for_verifier(self.account, "v")
            self.account.picked.add(FILE_ID)
            row, _ = GoogleConnections(CLIENT).connect_account(
                self.admin_owner_id,
                SignInCode(code, "v", RETURN_ADDRESS, began_at=0),
                file_id=FILE_ID,
            )
        for path, body in (
            (SIGN_IN_PATH, _CHOOSE),
            (COMPLETE_PATH, {"state": "s", "code": "c"}),
            (f"{CONNECTIONS_PATH}/{row.id}/files/get-sheets", {"fileId": FILE_ID}),
        ):
            resp = await self.client.post(path, json=body, headers=auth)
            await self.assert_refused(resp, 409, "not set up")
        await self.assert_refused(
            await self.client.get(FILES_PATH, headers=auth), 409, "not set up",
        )
        self.assertEqual([c["id"] for c in await self.list_connections(auth)], [row.id])
        resp = await self.client.delete(f"{CONNECTIONS_PATH}/{row.id}", headers=auth)
        self.assertEqual(resp.status, 204)


class _LogCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(name)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        # Formatted with its traceback, as it would be written.
        self.lines.append(self.format(record))


class TestNoSecretInLogsOrAnswers(GoogleRoutesTestCase):
    """Every path through Google, with LOG_LEVEL=DEBUG."""

    async def asyncSetUp(self) -> None:
        self.logs = _LogCollector()
        root = logging.getLogger()
        levels = {name: logging.getLogger(name).level for name in ("", "httpx", "httpcore")}
        root.addHandler(self.logs)
        root.setLevel(logging.DEBUG)
        hide_request_urls_in_logs()
        self.addCleanup(root.removeHandler, self.logs)
        for name, level in levels.items():
            self.addCleanup(logging.getLogger(name).setLevel, level)
        await super().asyncSetUp()

    async def test_nothing_secret_is_written(self) -> None:
        auth = await self._login()
        answers: list[str] = []

        async def keep(resp: ClientResponse) -> None:
            answers.append(await resp.text())

        connection_id = await self.connect_account(auth)
        sheets_path = f"{CONNECTIONS_PATH}/{connection_id}/files/get-sheets"
        failures: tuple[tuple[str, httpx.Response | Exception], ...] = (
            ("exchange", httpx.Response(400, json={"error": "invalid_grant"})),
            ("exchange", httpx.Response(200, json={"access_token": "ya29.odd-answer"})),
            ("exchange", httpx.ReadTimeout("ya29.odd-answer")),
            ("about", httpx.Response(500, content=EMAIL.encode())),
            ("file", RuntimeError("unexpected")),
        )
        for endpoint, answer in failures:
            back = await self.go_to_google(auth)
            self.google.answer(endpoint, answer)
            await keep(await self.complete(auth, back))
            del self.google.before[endpoint]
        await keep(await self.complete(auth, GoogleReturn("unknown-state", "4/odd-code", None)))
        for listed in (httpx.Response(500, content=b"Trades 2026"), httpx.ReadTimeout(FILE_ID)):
            self.google.answer("files", listed)
            resp = await self.client.get(FILES_PATH, headers=auth)
            self.assertIn("Try again later", await resp.text())
        self.google.access_tokens.clear()
        await keep(await self.client.post(sheets_path, json={"fileId": FILE_ID}, headers=auth))
        self.google.end_access(self.account)
        await keep(await self.client.post(sheets_path, json={"fileId": FILE_ID}, headers=auth))
        self.google.answer("revoke", httpx.ReadTimeout("slow"))
        await keep(await self.client.delete(f"{CONNECTIONS_PATH}/{connection_id}", headers=auth))
        await asyncio.sleep(0.05)

        logs, all_answers = "\n".join(self.logs.lines), "\n".join(answers)
        # The collector works, and the interesting lines are in it.
        self.assertIn("google.connections", logs)
        self.assertIn("unexpected", logs)
        verifiers = [
            pending.verifier for pending in
            self.app[routes._GOOGLE_STATE_KEY].pending_sign_ins._pending.values()
        ]
        secrets = [
            *self.google.issued_secrets, *verifiers, CLIENT.client_secret, "ya29.odd-answer",
            "4/odd-code", "unknown-state",
        ]
        self.assertGreater(len(secrets), 15)
        for secret in secrets:
            self.assertNotIn(secret, logs)
            self.assertNotIn(secret, all_answers)
        for private in (EMAIL, FILE_ID, "Trades 2026"):
            self.assertNotIn(private, logs)

    async def test_nothing_readable_is_stored(self) -> None:
        connection_id = await self.connect_account(await self._login())
        with connect(self.db_path) as conn:
            token = OwnedGoogleConnections(conn, self.admin_owner_id).get_refresh_token(
                connection_id,
            )
            dump = "\n".join(conn.iterdump())
        assert token is not None
        for secret in (token.value, EMAIL, self.account.permission_id):
            self.assertNotIn(secret, dump)
