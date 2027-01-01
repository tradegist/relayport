"""Two users of one console: neither sees, changes, tests or receives anything
of the other's.

Every route registered under the console API has a case here, declared with
``@_TRIED.covers``. ``TestEveryRouteHasACase`` fails when a route is added without
one, so a new endpoint cannot ship before its isolation was thought about. The
endpoints of an external service have theirs next to them, in its package of
``services/integrations/``.
"""

import json
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch

import relay_core.console
from relay_core import BrokerRelay
from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.sandbox_code import preview
from relay_core.console.sandbox_code.sample_trades import SAMPLE_TRADES
from relay_core.console.test_support import (
    NOTIFIERS_PATH,
    SESSION_PATH,
    USER_NAME,
    USER_PASSWORD,
    ConsoleTestCase,
    RoutesTriedWithTwoUsers,
    create_body,
    find_routes,
    make_relay,
)
from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.deliveries.latest_trades import OwnedLatestTrades
from relay_core.deliveries.store import DeliveryKey, OwnedDeliveries
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.notifier import notify
from relay_core.notifier.base_record import TradeQueueSettings
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.test_layers import find_modules_importing
from relay_core.user_code_sandbox.reply import SheetRow
from shared import BuySell, Trade

_RELAYS_PATH = f"{CONSOLE_API_PREFIX}/relays"
_NOTIFIER_PATH = f"{NOTIFIERS_PATH}/{{notifier_id}}"
_NOTIFIER_TEST_PATH = f"{NOTIFIERS_PATH}/{{notifier_id}}/test"
_NOTIFIER_TRY_PATH = f"{NOTIFIERS_PATH}/{{notifier_id}}/try-waiting-trades"
_UNSAVED_TEST_PATH = f"{NOTIFIERS_PATH}/test"

# The user's relay runs on the same broker as one of the admin's.
_USERS_RELAY = "5d0c7e19"

_RELAY_PATH = f"{_RELAYS_PATH}/{{relay_id}}"
_PREVIEW_TRADES_PATH = f"{CONSOLE_API_PREFIX}/sandbox-code/preview-trades"
_PREVIEW_PATH = f"{CONSOLE_API_PREFIX}/sandbox-code/preview"

_ADMINS_URL = "https://example.com/admins-hook"
_USERS_URL = "https://example.com/users-hook"

_TRIED = RoutesTriedWithTwoUsers()

# Routes that read or write nothing a user owns, with the reason. They act
# on the caller's own session only, which the token in the cookie names.
_ROUTES_WITHOUT_OWNED_DATA = {
    ("POST", SESSION_PATH): "Sign-in: there is no session yet",
    ("GET", SESSION_PATH): "Reports the caller's own session",
    ("DELETE", SESSION_PATH): "Ends the caller's own session",
}


class _TwoUsersTestCase(ConsoleTestCase):
    """The admin with two relays, and a second user with one."""

    def make_relays(self) -> dict[str, BrokerRelay]:
        self.user_owner_id: OwnerId = self.add_user(USER_NAME, USER_PASSWORD)
        return {
            "ibkr": make_relay("ibkr"),
            "kraken": make_relay("kraken"),
            _USERS_RELAY: make_relay(
                _USERS_RELAY, broker="ibkr", name="User's account", owner_id=self.user_owner_id,
            ),
        }

    async def _login_as_user(self) -> dict[str, str]:
        return await self._login(USER_PASSWORD, USER_NAME)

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
    @_TRIED.covers("GET", NOTIFIERS_PATH)
    async def test_list_holds_the_callers_notifiers_only(self) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)
        users = await self._create(user, settings={"url": _USERS_URL})

        admins_list = await (await self.client.get(NOTIFIERS_PATH, headers=admin)).json()
        users_list = await (await self.client.get(NOTIFIERS_PATH, headers=user)).json()

        self.assertEqual([n["id"] for n in admins_list["notifiers"]], [admins_id])
        self.assertEqual([n["id"] for n in users_list["notifiers"]], [users["id"]])
        self.assertNotIn(_ADMINS_URL, json.dumps(users_list))

    @_TRIED.covers("POST", NOTIFIERS_PATH)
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

    @_TRIED.covers("GET", _NOTIFIER_PATH)
    async def test_reading_another_users_notifier_answers_like_an_id_that_does_not_exist(
        self,
    ) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)

        theirs = await self.client.get(f"{NOTIFIERS_PATH}/{admins_id}", headers=user)
        missing = await self.client.get(f"{NOTIFIERS_PATH}/no-such-id", headers=user)

        self.assertEqual(theirs.status, 404)
        self.assertEqual(await theirs.json(), await missing.json())

    @_TRIED.covers("PATCH", _NOTIFIER_PATH)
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

    @_TRIED.covers("DELETE", _NOTIFIER_PATH)
    async def test_deleting_another_users_notifier_deletes_nothing(self) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)

        resp = await self.client.delete(f"{NOTIFIERS_PATH}/{admins_id}", headers=user)

        self.assertEqual(resp.status, 404)
        self.assertEqual(self._stored_ids_of(self.admin_owner_id), [admins_id])
        self.assertEqual(self._live_ids("ibkr"), [admins_id])

    @_TRIED.covers("POST", _NOTIFIER_TEST_PATH)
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

    async def test_another_users_names_are_free_to_use(self) -> None:
        admin, user = await self._login(), await self._login_as_user()
        await self._create_admins_notifier(admin, name="Journal")
        # Refusing the name would tell the user that somebody else has it.
        users = await self._create(user, name="Journal", settings={"url": _USERS_URL})
        other = await self._create(user, name="Other", settings={"url": _USERS_URL})
        renamed = await self.client.patch(
            f"{NOTIFIERS_PATH}/{other['id']}", json={"type": "webhook", "name": "journal 2"},
            headers=user,
        )
        self.assertEqual((users["name"], renamed.status), ("Journal", 200))
        # While the user's own second "Journal" is refused.
        own = await self.client.post(
            NOTIFIERS_PATH, json=create_body(name="JOURNAL", settings={"url": _USERS_URL}),
            headers=user,
        )
        self.assertEqual(own.status, 400)

    @_TRIED.covers("POST", _NOTIFIER_TRY_PATH)
    async def test_user_cannot_have_another_users_waiting_trades_tried(self) -> None:
        admin, user = await self._login(), await self._login_as_user()
        admins_id = await self._create_admins_notifier(admin)
        with patch(
            "relay_core.console.notifiers.routes.try_waiting_trades_on_request",
        ) as try_on_request, patch.object(
            # The stored record says that its type uses the trade queue.
            WebhookRecord, "trade_queue_settings", new_callable=PropertyMock,
            return_value=TradeQueueSettings(keep_unsent_days=7, saves_last_code_error=True),
        ), patch("relay_core.console.notifiers.queue_status._TRY_OUTCOME_WAIT_S", 0.0):
            resp = await self.client.post(
                f"{NOTIFIERS_PATH}/{admins_id}/try-waiting-trades", headers=user,
            )
            self.assertEqual(resp.status, 404)
            try_on_request.assert_not_called()
            # The same request of its owner reaches the queue, for that owner.
            try_on_request.return_value = "trying"
            own = await self.client.post(
                f"{NOTIFIERS_PATH}/{admins_id}/try-waiting-trades", headers=admin,
            )
            self.assertEqual(own.status, 200, await own.text())
            try_on_request.assert_called_once_with(self.admin_owner_id, admins_id)

    @_TRIED.covers("POST", _UNSAVED_TEST_PATH)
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
    @_TRIED.covers("GET", _RELAYS_PATH)
    async def test_list_holds_the_callers_relays_only(self) -> None:
        admin, user = await self._login(), await self._login_as_user()

        admins = await (await self.client.get(_RELAYS_PATH, headers=admin)).json()
        users = await (await self.client.get(_RELAYS_PATH, headers=user)).json()

        self.assertEqual([relay["id"] for relay in admins["relays"]], ["ibkr", "kraken"])
        self.assertEqual(
            users["relays"],
            [{"id": _USERS_RELAY, "broker": "ibkr", "name": "User's account"}],
        )


class TestLatestTradesOfAnotherUser(_TwoUsersTestCase):
    """The admin and the user each have a latest trade, and a relay on the same broker."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self._store_trade(self.admin_owner_id, "ibkr", "admins-order")
        self._store_trade(self.user_owner_id, _USERS_RELAY, "users-order")
        self.user = await self._login_as_user()

    def _store_trade(self, owner_id: OwnerId, relay_id: str, order_id: str) -> None:
        trade = Trade(
            source="flex", symbol="AAPL", assetClass="equity", side=BuySell.BUY,
            volume=1, price=100, cost=100, fee=0, orderId=order_id,
            timestamp="2026-01-02T10:00:00", execIds=["TX1"], fillCount=1, raw={},
        )
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            OwnedLatestTrades(conn, owner_id).record_trade(
                RelayId(relay_id), trade, executed_at=100, is_made_up=False,
            )

    def _stored_order_ids(self, owner_id: OwnerId) -> list[str]:
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            return [
                latest.trade.orderId
                for latest in OwnedLatestTrades(conn, owner_id).list_latest_trades()
            ]

    @_TRIED.covers("GET", _PREVIEW_TRADES_PATH)
    async def test_list_holds_the_callers_relays_and_trades_only(self) -> None:
        resp = await self.client.get(_PREVIEW_TRADES_PATH, headers=self.user)
        body = await resp.json()
        [relay] = body["relays"]
        self.assertEqual(relay["relayId"], _USERS_RELAY)
        [latest] = relay["latestTrades"]
        self.assertEqual(latest["context"]["trade"]["orderId"], "users-order")
        self.assertNotIn("admins-order", json.dumps(body))

    async def test_trade_stored_for_a_relay_of_another_user_is_not_shown(self) -> None:
        """Neither to its owner, who does not run that relay, nor to the relay's."""
        self._store_trade(self.user_owner_id, "ibkr", "misplaced-order")
        admin = await self._login()
        for auth in (self.user, admin):
            resp = await self.client.get(_PREVIEW_TRADES_PATH, headers=auth)
            self.assertNotIn("misplaced-order", await resp.text())

    @_TRIED.covers("PATCH", _RELAY_PATH)
    async def test_setting_of_another_users_relay_answers_like_an_unknown_one(self) -> None:
        body = {"keepsLatestTrade": False}
        theirs = await self.client.patch(f"{_RELAYS_PATH}/ibkr", json=body, headers=self.user)
        missing = await self.client.patch(f"{_RELAYS_PATH}/missing", json=body, headers=self.user)
        self.assertEqual((theirs.status, missing.status), (404, 404))
        self.assertEqual(await theirs.json(), await missing.json())
        self.assertEqual(self._stored_order_ids(self.admin_owner_id), ["admins-order"])
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            for owner_id in (self.admin_owner_id, self.user_owner_id):
                self.assertEqual(
                    OwnedLatestTrades(conn, owner_id).find_relays_keeping_none(), set(),
                )

    async def test_limits_per_minute_are_counted_per_user(self) -> None:
        admin = await self._login()
        change = {"keepsLatestTrade": True}
        code = {"sandboxCode": "return [1]", "relays": []}
        with patch.object(
            preview, "run_user_code",
            side_effect=lambda _code, inputs, **_: [SheetRow([1])] * len(inputs),
        ), patch("relay_core.console.api.time.monotonic", return_value=1000.0):
            previews, changes = [], []
            # One more than a minute allows.
            for _ in range(21):
                answer = await self.client.post(_PREVIEW_PATH, json=code, headers=self.user)
                previews.append(answer.status)
                answer = await self.client.patch(
                    f"{_RELAYS_PATH}/{_USERS_RELAY}", json=change, headers=self.user,
                )
                changes.append(answer.status)
            self.assertEqual((previews[-1], changes[-1]), (429, 429))
            admins_preview = await self.client.post(_PREVIEW_PATH, json=code, headers=admin)
            admins_change = await self.client.patch(
                f"{_RELAYS_PATH}/ibkr", json=change, headers=admin,
            )
        self.assertEqual((admins_preview.status, admins_change.status), (200, 200))

    @_TRIED.covers("POST", _PREVIEW_PATH)
    async def test_preview_runs_on_the_callers_trades_only(self) -> None:
        for relays in (None, ["ibkr"], ["ibkr", _USERS_RELAY]):
            with self.subTest(relays=relays), patch.object(
                preview, "run_user_code",
                side_effect=lambda _code, inputs, **_: [SheetRow([1])] * len(inputs),
            ) as run:
                resp = await self.client.post(
                    _PREVIEW_PATH, json={"sandboxCode": "return [1]", "relays": relays},
                    headers=self.user,
                )
                self.assertEqual(resp.status, 200, await resp.text())
                order_ids = [
                    user_code_input.trade.orderId
                    for user_code_input in run.call_args.args[1][len(SAMPLE_TRADES):]
                ]
                self.assertEqual(order_ids, [] if relays == ["ibkr"] else ["users-order"])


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
            (method, path) for method, path in find_routes(self.app)
            if path.startswith(f"{CONSOLE_API_PREFIX}/")
        }
        self.assertTrue(registered)
        without_a_case = registered - _TRIED.routes - set(_ROUTES_WITHOUT_OWNED_DATA)
        self.assertEqual(
            without_a_case, set(),
            "Console routes with no two-user test in this module: add one with @_TRIED.covers, "
            "or declare in _ROUTES_WITHOUT_OWNED_DATA why the route needs none",
        )
        # A case for a route that is gone would hide a typo in a path.
        self.assertEqual((_TRIED.routes | set(_ROUTES_WITHOUT_OWNED_DATA)) - registered, set())


class TestConsoleCodeDoesNotReachEveryOwnersRows(unittest.TestCase):
    """Code that serves a user must not import a module that goes through
    every owner's rows (``all_owners``)."""

    def test_no_console_module_imports_an_all_owners_module(self) -> None:
        console_dir = Path(relay_core.console.__file__).parent
        self.assertEqual(find_modules_importing(console_dir, "all_owners"), [])


if __name__ == "__main__":
    unittest.main()
