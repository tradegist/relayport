"""Two users of one console: neither sees, changes, tests or receives anything
of the other's.

Every route registered under the console API has a case here, declared with
``@covers``. ``TestEveryRouteHasACase`` fails when a route is added without
one, so a new endpoint cannot ship before its isolation was thought about.
"""

import ast
import json
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar
from unittest.mock import MagicMock, patch

import relay_core.console
from relay_core import BrokerRelay
from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.test_support import (
    NOTIFIERS_PATH,
    SESSION_PATH,
    ConsoleTestCase,
    create_body,
    make_relay,
)
from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.deliveries.store import DeliveryKey, OwnedDeliveries
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.notifier import notify
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

_RELAYS_PATH = f"{CONSOLE_API_PREFIX}/relays"
_NOTIFIER_PATH = f"{NOTIFIERS_PATH}/{{notifier_id}}"
_NOTIFIER_TEST_PATH = f"{NOTIFIERS_PATH}/{{notifier_id}}/test"
_UNSAVED_TEST_PATH = f"{NOTIFIERS_PATH}/test"

_USER_NAME = "user@example.com"
_USER_PASSWORD = "another-long-password"

# The user's relay runs on the same broker as one of the admin's.
_USERS_RELAY = "5d0c7e19"

_ADMINS_URL = "https://example.com/admins-hook"
_USERS_URL = "https://example.com/users-hook"

_TestMethod = TypeVar("_TestMethod", bound=Callable[..., Any])

# The routes a test in this module tries with two users: (method, path).
_COVERED_ROUTES: set[tuple[str, str]] = set()

# Routes that read or write nothing a user owns, with the reason. They act
# on the caller's own session only, which the token in the cookie names.
_ROUTES_WITHOUT_OWNED_DATA = {
    ("POST", SESSION_PATH): "Sign-in: there is no session yet",
    ("GET", SESSION_PATH): "Reports the caller's own session",
    ("DELETE", SESSION_PATH): "Ends the caller's own session",
}


def covers(method: str, path: str) -> Callable[[_TestMethod], _TestMethod]:
    """Declare that a test tries the route *method* *path* with two users."""
    def register(test_method: _TestMethod) -> _TestMethod:
        _COVERED_ROUTES.add((method, path))
        return test_method
    return register


class _TwoUsersTestCase(ConsoleTestCase):
    """The admin with two relays, and a second user with one."""

    def make_relays(self) -> dict[str, BrokerRelay]:
        self.user_owner_id: OwnerId = self.add_user(_USER_NAME, _USER_PASSWORD)
        return {
            "ibkr": make_relay("ibkr"),
            "kraken": make_relay("kraken"),
            _USERS_RELAY: make_relay(
                _USERS_RELAY, broker="ibkr", name="User's account", owner_id=self.user_owner_id,
            ),
        }

    async def _login_as_user(self) -> dict[str, str]:
        return await self._login(_USER_PASSWORD, _USER_NAME)

    async def _create_admins_notifier(self, admin: dict[str, str], **overrides: Any) -> str:
        created = await self._create(admin, settings={"url": _ADMINS_URL}, **overrides)
        notifier_id: str = created["id"]
        return notifier_id

    def _stored_ids_of(self, owner_id: OwnerId) -> list[str]:
        with connect(self.db_path) as conn:
            return [row.id for row in OwnedNotifiers(conn, owner_id).list_notifiers()]

    def _live_ids(self, relay_id: str) -> list[str]:
        return [notifier.instance_label for notifier in self.relays[relay_id].notifiers]


class TestNotifiersOfAnotherUser(_TwoUsersTestCase):
    @covers("GET", NOTIFIERS_PATH)
    async def test_list_holds_the_callers_notifiers_only(self) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)
        users = await self._create(user, settings={"url": _USERS_URL})

        admins_list = await (await self.client.get(NOTIFIERS_PATH, headers=admin)).json()
        users_list = await (await self.client.get(NOTIFIERS_PATH, headers=user)).json()

        self.assertEqual([n["id"] for n in admins_list["notifiers"]], [admins_id])
        self.assertEqual([n["id"] for n in users_list["notifiers"]], [users["id"]])
        self.assertNotIn(_ADMINS_URL, json.dumps(users_list))

    @covers("POST", NOTIFIERS_PATH)
    async def test_created_notifier_belongs_to_the_caller_and_reaches_their_relays_only(
        self,
    ) -> None:
        user = await self._login_as_user()
        # No relay listed: every relay of the caller, and no relay of anyone else.
        created = await self._create(user, settings={"url": _USERS_URL}, relays=None)

        self.assertEqual(self._stored_ids_of(self.user_owner_id), [created["id"]])
        self.assertEqual(self._stored_ids_of(self.admin_owner_id), [])
        self.assertEqual(self._live_ids(_USERS_RELAY), [created["id"]])
        self.assertEqual(self._live_ids("ibkr"), [])
        self.assertEqual(self._live_ids("kraken"), [])

    async def test_notifier_cannot_be_scoped_to_another_users_relay(self) -> None:
        """Another user's relay is as unknown as one that does not exist."""
        user = await self._login_as_user()
        resp = await self.client.post(
            NOTIFIERS_PATH, json=create_body(relays=["ibkr"]), headers=user,
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["fields"], {"relays.0": "Unknown relay"})
        self.assertEqual(self._stored_count(), 0)

    @covers("GET", _NOTIFIER_PATH)
    async def test_reading_another_users_notifier_answers_like_an_id_that_does_not_exist(
        self,
    ) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)

        theirs = await self.client.get(f"{NOTIFIERS_PATH}/{admins_id}", headers=user)
        missing = await self.client.get(f"{NOTIFIERS_PATH}/no-such-id", headers=user)

        self.assertEqual(theirs.status, 404)
        self.assertEqual(await theirs.json(), await missing.json())

    @covers("PATCH", _NOTIFIER_PATH)
    async def test_changing_another_users_notifier_changes_nothing(self) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)
        live_before = self.relays["ibkr"].notifiers

        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{admins_id}",
            json={"type": "webhook", "enabled": False, "settings": {"url": _USERS_URL}}, headers=user,
        )

        self.assertEqual(resp.status, 404)
        stored = await (await self.client.get(f"{NOTIFIERS_PATH}/{admins_id}", headers=admin)).json()
        self.assertEqual((stored["enabled"], stored["settings"]["url"]), (True, _ADMINS_URL))
        # The admin's relays were not even rebuilt.
        self.assertIs(self.relays["ibkr"].notifiers, live_before)

    async def test_own_notifier_cannot_be_moved_to_another_users_relay(self) -> None:
        user = await self._login_as_user()
        created = await self._create(user, settings={"url": _USERS_URL})
        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", "relays": ["kraken"]}, headers=user,
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(self._live_ids("kraken"), [])
        self.assertEqual(self._live_ids(_USERS_RELAY), [created["id"]])

    @covers("DELETE", _NOTIFIER_PATH)
    async def test_deleting_another_users_notifier_deletes_nothing(self) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)

        resp = await self.client.delete(f"{NOTIFIERS_PATH}/{admins_id}", headers=user)

        self.assertEqual(resp.status, 404)
        self.assertEqual(self._stored_ids_of(self.admin_owner_id), [admins_id])
        self.assertEqual(self._live_ids("ibkr"), [admins_id])

    @covers("POST", _NOTIFIER_TEST_PATH)
    @patch("relay_core.notifier.webhook.notifier.httpx.post")
    async def test_testing_another_users_notifier_sends_nothing(
        self, mock_post: MagicMock,
    ) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)

        resp = await self.client.post(f"{NOTIFIERS_PATH}/{admins_id}/test", headers=user)
        with_patch = await self.client.post(
            f"{NOTIFIERS_PATH}/{admins_id}/test",
            json={"type": "webhook", "settings": {"url": _USERS_URL}}, headers=user,
        )

        self.assertEqual((resp.status, with_patch.status), (404, 404))
        mock_post.assert_not_called()

    @covers("POST", _UNSAVED_TEST_PATH)
    @patch("relay_core.notifier.webhook.notifier.httpx.post")
    async def test_unsaved_test_delivery_is_sent_as_the_callers_own_relay(
        self, mock_post: MagicMock,
    ) -> None:
        mock_post.return_value = MagicMock(status_code=200)
        user = await self._login_as_user()

        refused = await self.client.post(
            _UNSAVED_TEST_PATH, json=create_body(relays=["ibkr"]), headers=user,
        )
        self.assertEqual(refused.status, 400)
        mock_post.assert_not_called()

        sent = await self.client.post(
            _UNSAVED_TEST_PATH, json=create_body(relays=None), headers=user,
        )
        self.assertEqual(sent.status, 200, await sent.text())
        body = json.loads(mock_post.call_args.kwargs["content"])
        # Never the admin's relay, although it is the first one running.
        self.assertEqual(body["relayId"], _USERS_RELAY)


class TestRelaysOfAnotherUser(_TwoUsersTestCase):
    @covers("GET", _RELAYS_PATH)
    async def test_list_holds_the_callers_relays_only(self) -> None:
        admin, user = await self._login(), await self._login_as_user()

        admins = await (await self.client.get(_RELAYS_PATH, headers=admin)).json()
        users = await (await self.client.get(_RELAYS_PATH, headers=user)).json()

        self.assertEqual([relay["id"] for relay in admins["relays"]], ["ibkr", "kraken"])
        self.assertEqual(
            users["relays"],
            [{"id": _USERS_RELAY, "broker": "ibkr", "name": "User's account"}],
        )


class TestDeliveriesOfAnotherUser(_TwoUsersTestCase):
    def _record_delivered(self, owner_id: OwnerId, relay_id: str, notifier_id: str) -> None:
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            OwnedDeliveries(conn, owner_id).record_send_outcome(
                DeliveryKey(
                    relay_id=RelayId(relay_id), delivery_id="d1", notifier_id=notifier_id,
                ),
                notifier_name="Hook", state="delivered", attempts=1, error=None,
                now=int(time.time()),
            )

    async def test_delivery_summaries_hold_the_callers_deliveries_only(self) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)
        users = await self._create(user, settings={"url": _USERS_URL})
        self._record_delivered(self.admin_owner_id, "ibkr", admins_id)

        admins_list = await (await self.client.get(NOTIFIERS_PATH, headers=admin)).json()
        users_list = await (await self.client.get(NOTIFIERS_PATH, headers=user)).json()

        self.assertEqual(list(admins_list["deliverySummaries"]), [admins_id])
        self.assertEqual(users_list["deliverySummaries"], {})

        # A row under the user's own notifier id shows up for the user only.
        self._record_delivered(self.user_owner_id, _USERS_RELAY, users["id"])
        users_list = await (await self.client.get(NOTIFIERS_PATH, headers=user)).json()
        self.assertEqual(list(users_list["deliverySummaries"]), [users["id"]])


class TestTradesReachTheOwnersNotifiersOnly(_TwoUsersTestCase):
    """Both users have a notifier for all relays, on the same broker."""

    def _dispatch(self, relay_id: str) -> None:
        """Dispatch the way the engines do — through the relay's live list."""
        relay = self.relays[relay_id]
        notify(
            relay.notifiers,
            WebhookPayloadTrades(broker=relay.broker, relayId=relay.id, data=[], errors=["x"]),
            relay_id=relay.id, owner_id=relay.owner_id,
        )

    @patch("relay_core.notifier.log_payload")
    @patch("relay_core.notifier.webhook.notifier.httpx.post")
    async def test_each_relay_sends_to_its_owners_destination(
        self, mock_post: MagicMock, _audit: MagicMock,
    ) -> None:
        mock_post.return_value = MagicMock(status_code=200)
        admin, user = await self._login(), await self._login_as_user()
        await self._create_admins_notifier(admin, relays=None)
        await self._create(user, settings={"url": _USERS_URL}, relays=None)

        self._dispatch("ibkr")
        self.assertEqual([call.args[0] for call in mock_post.call_args_list], [_ADMINS_URL])

        mock_post.reset_mock()
        self._dispatch(_USERS_RELAY)
        self.assertEqual([call.args[0] for call in mock_post.call_args_list], [_USERS_URL])

    async def test_one_users_change_does_not_rebuild_the_others_relays(self) -> None:
        admin, user = await self._login(), await self._login_as_user()
        await self._create_admins_notifier(admin)
        admins_live = self.relays["ibkr"].notifiers

        created = await self._create(user, settings={"url": _USERS_URL})
        await self.client.delete(f"{NOTIFIERS_PATH}/{created['id']}", headers=user)

        self.assertIs(self.relays["ibkr"].notifiers, admins_live)


class TestEveryRouteHasACase(ConsoleTestCase):
    async def test_every_console_route_is_tried_with_two_users_or_declared_not_owned(
        self,
    ) -> None:
        registered = {
            (route.method, route.resource.canonical)
            for route in self.app.router.routes()
            if route.resource is not None
            and route.resource.canonical.startswith(f"{CONSOLE_API_PREFIX}/")
            # aiohttp adds a HEAD route to every GET route.
            and route.method != "HEAD"
        }
        self.assertTrue(registered)
        without_a_case = registered - _COVERED_ROUTES - set(_ROUTES_WITHOUT_OWNED_DATA)
        self.assertEqual(
            without_a_case, set(),
            "Console routes with no two-user test in this module: add one with @covers, "
            "or declare in _ROUTES_WITHOUT_OWNED_DATA why the route needs none",
        )
        # A case for a route that is gone would hide a typo in a path.
        self.assertEqual((_COVERED_ROUTES | set(_ROUTES_WITHOUT_OWNED_DATA)) - registered, set())


class TestConsoleCodeDoesNotReachEveryOwnersRows(unittest.TestCase):
    """Code that serves a user must not import a module that goes through
    every owner's rows (``all_owners``)."""

    def test_no_console_module_imports_an_all_owners_module(self) -> None:
        console_dir = Path(relay_core.console.__file__).parent
        offenders = []
        for path in sorted(console_dir.rglob("*.py")):
            if path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom):
                    imported = [node.module or "", *(alias.name for alias in node.names)]
                elif isinstance(node, ast.Import):
                    imported = [alias.name for alias in node.names]
                else:
                    continue
                if any("all_owners" in name for name in imported):
                    offenders.append(str(path.relative_to(console_dir)))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
