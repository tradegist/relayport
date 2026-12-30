"""Two users of one console: neither reaches the Google accounts of the other.

Every endpoint of this package has a case here, declared with
``@_TRIED.covers``, and ``TestEveryRouteHasACase`` fails when one is added
without.
"""

import unittest
from pathlib import Path

import integrations.google.console
from integrations.google.console.test_routes import (
    COMPLETE_PATH,
    CONNECTIONS_PATH,
    EMAIL,
    FILE_ID,
    GOOGLE_PATH,
    SIGN_IN_PATH,
    GoogleRoutesTestCase,
)
from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.test_support import (
    USER_NAME,
    USER_PASSWORD,
    RoutesTriedWithTwoUsers,
    find_routes,
)
from relay_core.routes import create_app
from relay_core.test_layers import find_modules_importing

_CONNECTION_PATH = f"{CONNECTIONS_PATH}/{{connection_id}}"
_LIST_FILES_PATH = f"{GOOGLE_PATH}/files"
_GET_SHEETS_PATH = f"{_CONNECTION_PATH}/files/get-sheets"

_TRIED = RoutesTriedWithTwoUsers()


class TestGoogleConnectionsOfAnotherUser(GoogleRoutesTestCase):
    """The admin has a connection. The user tries every route with its id."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.add_user(USER_NAME, USER_PASSWORD)
        self.admin = await self._login()
        self.user = await self._login(USER_PASSWORD, USER_NAME)
        self.admins_id = await self.connect_account(self.admin)

    async def _assert_answers_like_a_missing_one(
        self, method: str, path: str, body: dict[str, str] | None = None,
    ) -> None:
        """*path* and *body* name the connection with ``{connection_id}``."""
        answers = []
        for connection_id in (self.admins_id, "0" * 32):
            resp = await self.client.request(
                method, path.replace("{connection_id}", connection_id), headers=self.user,
                json=body and {
                    name: value.replace("{connection_id}", connection_id)
                    for name, value in body.items()
                },
            )
            answers.append((resp.status, await resp.text()))
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[0][0], 404)

    @_TRIED.covers("GET", CONNECTIONS_PATH)
    async def test_list_holds_the_callers_accounts_only(self) -> None:
        self.assertEqual(await self.list_connections(self.user), [])
        users_id = await self.connect_account(self.user)
        self.assertNotEqual(users_id, self.admins_id)
        self.assertEqual([c["id"] for c in await self.list_connections(self.user)], [users_id])
        self.assertEqual(
            [c["id"] for c in await self.list_connections(self.admin)], [self.admins_id],
        )

    @_TRIED.covers("POST", SIGN_IN_PATH)
    async def test_sign_in_cannot_name_it(self) -> None:
        """It would also tell the email address of its account."""
        for purpose in ("choose_spreadsheet", "reconnect"):
            await self._assert_answers_like_a_missing_one(
                "POST", SIGN_IN_PATH,
                {"purpose": purpose, "connectionId": "{connection_id}"},
            )

    @_TRIED.covers("POST", COMPLETE_PATH)
    async def test_sign_in_is_completed_for_the_user_who_began_it_only(self) -> None:
        back = await self.go_to_google(self.admin)
        resp = await self.complete(self.user, back)
        self.assertEqual(resp.status, 400)
        self.assertNotIn(EMAIL, await resp.text())
        self.assertEqual(await self.list_connections(self.user), [])

    @_TRIED.covers("DELETE", _CONNECTION_PATH)
    async def test_cannot_be_disconnected(self) -> None:
        await self._assert_answers_like_a_missing_one("DELETE", _CONNECTION_PATH)
        self.assertEqual(len(await self.list_connections(self.admin)), 1)
        self.assertEqual(self.google.calls["revoke"], 0)

    @_TRIED.covers("GET", _LIST_FILES_PATH)
    async def test_its_files_are_not_listed(self) -> None:
        resp = await self.client.get(_LIST_FILES_PATH, headers=self.user)
        self.assertEqual((resp.status, await resp.json()), (200, {"accounts": []}))
        users = self.google.add_account("user@example.com")
        users.add_file(FILE_ID)
        users_id = await self.connect_account(self.user, users)
        for auth, connection_id in ((self.user, users_id), (self.admin, self.admins_id)):
            resp = await self.client.get(_LIST_FILES_PATH, headers=auth)
            self.assertEqual(
                [account["connectionId"] for account in (await resp.json())["accounts"]],
                [connection_id],
            )

    @_TRIED.covers("POST", _GET_SHEETS_PATH)
    async def test_its_files_cannot_be_read(self) -> None:
        calls = self.google.calls["file"]
        await self._assert_answers_like_a_missing_one("POST", _GET_SHEETS_PATH, {"fileId": FILE_ID})
        self.assertEqual(self.google.calls["file"], calls)


class TestEveryRouteHasACase(GoogleRoutesTestCase):
    async def test_every_google_route_is_tried_with_two_users(self) -> None:
        added = find_routes(self.app) - find_routes(create_app(list(self.relays.values())))
        self.assertTrue(added)
        self.assertEqual(added, _TRIED.routes)

    async def test_every_google_route_is_where_the_session_is_checked(self) -> None:
        added = find_routes(self.app) - find_routes(create_app(list(self.relays.values())))
        self.assertEqual(
            [path for _, path in added if not path.startswith(f"{CONSOLE_API_PREFIX}/")], [],
        )


class TestConsoleCodeDoesNotReachEveryOwnersRows(unittest.TestCase):
    def test_no_module_that_serves_a_user_imports_an_all_owners_module(self) -> None:
        directory = Path(integrations.google.console.__file__).parent
        self.assertEqual(find_modules_importing(directory, "all_owners"), [])


# The tests of the imported base class run in its own module.
del GoogleRoutesTestCase

if __name__ == "__main__":
    unittest.main()
