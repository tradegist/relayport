"""Unit tests for the development-only fake-fill route."""

import os
import tempfile
import unittest
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, get_args
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from relay_core import BrokerRelay
from relay_core.context import _reset, init_relays
from relay_core.dedup import get_processed_ids, init_db
from relay_core.deliveries import latest_trade_recorder
from relay_core.deliveries.latest_trades import OwnedLatestTrades
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.notifier.google_sheet.record import build_google_sheet_notifier
from relay_core.notifier.google_sheet.sheet_access import register_sheet_access
from relay_core.notifier.google_sheet.test_support import (
    CELL,
    FakeCodeRuns,
    FakeSheetAccess,
    make_record,
)
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.test_support import rejected_with
from relay_core.notifier.webhook.notifier import WebhookConfig, WebhookNotifier
from relay_core.notifier.webhook.test_support import POST_TO_RECEIVER, receiver_answer
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.routes import create_app, start_api_server
from relay_core.routes.fake_fill import (
    FAKE_FILL_PATH,
    MAX_FAKE_FILLS,
    FakeFillRequest,
    build_fake_fills,
    with_ids,
)
from shared import BuySell, RelayName

_TOKEN = "test-secret-token"
_AUTH = {"Authorization": f"Bearer {_TOKEN}"}
_URL = "/relays/ibkr/fake-fill"

# The owner of a relay and its notifiers when the web console is on.
_OWNER = OwnerId("a" * 32)


def _notifier(
    notifier_id: str, error: Exception | None = None, *, owner_id: OwnerId | None = None,
) -> MagicMock:
    """A notifier stand-in: its store id is ``instance_label``.

    Nobody owns it unless *owner_id* is given, as with the web console off.
    """
    notifier = MagicMock()
    notifier.owner_id = owner_id
    notifier.instance_label = notifier_id
    notifier.display_name = f"Notifier {notifier_id}"
    notifier.send.side_effect = error
    return notifier


def _has_fake_fill_route(app: web.Application) -> bool:
    return FAKE_FILL_PATH in {resource.canonical for resource in app.router.resources()}


class _FakeFillTestCase(AioHTTPTestCase):
    """Debug mode on, console off, one relay loaded without an adapter."""

    env: dict[str, str] = {"DEBUG_WEBHOOK_PATH": "local-dev"}  # noqa: RUF012 — read-only test config
    is_local_stack = False

    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dedup_path = str(Path(tmp.name) / "dedup.db")
        self.deliveries_db_path = str(Path(tmp.name) / "deliveries.db")
        env_patcher = patch.dict(os.environ, {
            "API_TOKEN": _TOKEN,
            "FX_RATES_ENABLED": "false",
            "WEB_CONSOLE_ENABLED": "false",
            "DELIVERIES_DB_PATH": self.deliveries_db_path,
            **self.env,
        })
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        if "DEBUG_WEBHOOK_PATH" not in self.env:
            os.environ.pop("DEBUG_WEBHOOK_PATH", None)
        os.environ.pop("DELIVERY_RETRY_DELAYS_S", None)

        from relay_core.fx import _reset_for_tests

        _reset_for_tests()
        self.addCleanup(_reset_for_tests)
        for target in (
            "relay_core.notifier.send_alert",
            "relay_core.notifier.log_payload",
            "relay_core.listener_engine.log_fills",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The route dispatches through the default dedup db path.
        dedup_patcher = patch("relay_core.dedup.DEDUP_DB_PATH", self.dedup_path)
        dedup_patcher.start()
        self.addCleanup(dedup_patcher.stop)

        self.relay = BrokerRelay(id=RelayId("ibkr"), broker="ibkr", name="ibkr", notifiers=[])
        _reset()
        init_relays([self.relay])
        self.addCleanup(_reset)
        await super().asyncSetUp()

    async def get_application(self) -> web.Application:
        return create_app([self.relay], is_local_stack=self.is_local_stack)

    async def _post(self, body: dict[str, Any], url: str = _URL) -> tuple[int, dict[str, Any]]:
        resp = await self.client.post(url, json=body, headers=_AUTH)
        data: dict[str, Any] = await resp.json()
        return resp.status, data

    def _is_marked(self, exec_id: str) -> bool:
        conn = init_db(Path(self.dedup_path))
        try:
            return bool(get_processed_ids(conn, {f"ibkr:{exec_id}"}))
        finally:
            conn.close()


class TestFakeFill(_FakeFillTestCase):
    async def test_sell_reaches_the_notifier_signed_and_is_marked(self) -> None:
        notifier = _notifier("a")
        self.relay.notifiers = [notifier]

        status, data = await self._post(
            {"side": "sell", "symbol": "ACME", "volume": 3, "price": 50},
        )

        self.assertEqual(status, 200, data)
        self.assertEqual(data["relay"], "ibkr")
        payload: WebhookPayloadTrades = notifier.send.call_args.args[0]
        trade = payload.data[0]
        self.assertEqual((trade.symbol, trade.side), ("ACME", BuySell.SELL))
        # The sign convention applies to a fake fill as to a real one.
        self.assertEqual((trade.volume, trade.cost, trade.price), (-3.0, 150.0, 50.0))
        self.assertEqual(trade.execIds, [data["execId"]])
        self.assertTrue(self._is_marked(data["execId"]))

    async def test_buy_is_signed_the_other_way(self) -> None:
        notifier = _notifier("a")
        self.relay.notifiers = [notifier]
        await self._post({"side": "buy", "volume": 2, "price": 10})
        trade = notifier.send.call_args.args[0].data[0]
        self.assertEqual((trade.volume, trade.cost), (2.0, -20.0))

    async def test_each_request_is_a_new_trade_unless_ids_are_given(self) -> None:
        _, first = await self._post({"side": "buy"})
        _, second = await self._post({"side": "buy"})
        self.assertNotEqual(first["execId"], second["execId"])
        self.assertNotEqual(first["orderId"], second["orderId"])

    async def test_repeated_exec_id_is_dropped_by_dedup_once_processed(self) -> None:
        notifier = _notifier("a")
        self.relay.notifiers = [notifier]
        body = {"side": "buy", "execId": "FAKE-1", "orderId": "ORD-1"}
        await self._post(body)
        status, _ = await self._post(body)
        self.assertEqual(status, 200)
        notifier.send.assert_called_once()

    async def test_every_notifier_failing_leaves_the_fill_unmarked(self) -> None:
        notifier = _notifier("a", rejected_with(503))
        self.relay.notifiers = [notifier]
        body = {"side": "buy", "execId": "FAKE-2", "orderId": "ORD-2"}

        status, data = await self._post(body)

        self.assertEqual(status, 502)
        self.assertIn("NOT marked processed", data["error"])
        self.assertEqual(data["execId"], "FAKE-2")
        self.assertFalse(self._is_marked("FAKE-2"))

        # The same request sends it again, as an engine would.
        notifier.send.side_effect = None
        status, _ = await self._post(body)
        self.assertEqual(status, 200)
        self.assertEqual(notifier.send.call_count, 2)
        self.assertTrue(self._is_marked("FAKE-2"))

    async def test_partial_failure_is_recorded_and_queued(self) -> None:
        self.relay.owner_id = _OWNER
        self.relay.records_deliveries = True
        self.relay.notifiers = [
            _notifier("a", owner_id=_OWNER), _notifier("b", rejected_with(503), owner_id=_OWNER),
        ]

        status, data = await self._post({"side": "sell"})

        self.assertEqual(status, 200, data)
        self.assertTrue(self._is_marked(data["execId"]))
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            states = dict(conn.execute("SELECT notifier_id, state FROM deliveries"))
        self.assertEqual(states, {"a": "delivered", "b": "retrying"})

    async def test_its_trade_is_kept_as_made_up_on_a_relay_for_fake_fills_only(self) -> None:
        self.relay.owner_id = _OWNER
        self.relay.records_deliveries = True
        # The start makes the file before a fill can arrive.
        with connect_deliveries_db(self.deliveries_db_path):
            pass
        latest_trade_recorder.start_latest_trade_recorder()
        self.addCleanup(latest_trade_recorder._reset)

        # On a relay that also gets real trades, then on one that gets no others.
        await self._post({"side": "sell"})
        self.relay.is_fake_fill_only = True
        _, data = await self._post({"side": "sell"})
        latest_trade_recorder._reset()

        with connect_deliveries_db(self.deliveries_db_path) as conn:
            [latest] = OwnedLatestTrades(conn, _OWNER).list_latest_trades()
        self.assertTrue(latest.is_made_up)
        self.assertEqual(latest.trade.orderId, data["orderId"])

    async def test_count_sends_that_many_trades_in_one_payload(self) -> None:
        notifier = _notifier("a")
        self.relay.notifiers = [notifier]
        status, data = await self._post({"side": "buy", "count": 30, "orderId": "ORD"})
        self.assertEqual((status, data["count"], data["orderId"]), (200, 30, "ORD"))
        notifier.send.assert_called_once()
        trades = notifier.send.call_args.args[0].data
        # In the order of their numbers, a second apart.
        self.assertEqual([trade.orderId for trade in trades], [f"ORD-{n}" for n in range(1, 31)])
        self.assertEqual(len({trade.timestamp for trade in trades}), 30)
        self.assertTrue(self._is_marked(f"{data['execId']}-30"))

        status, _ = await self._post({
            "side": "buy", "count": 30, "orderId": "ORD", "execId": data["execId"],
        })
        self.assertEqual(status, 200)
        notifier.send.assert_called_once()

    async def test_count_is_limited(self) -> None:
        for count in (0, -1, MAX_FAKE_FILLS + 1):
            status, data = await self._post({"side": "buy", "count": count})
            self.assertEqual(status, 400)
            self.assertIn("count", data["error"])

    async def test_unknown_relay_is_404(self) -> None:
        status, data = await self._post({"side": "buy"}, url="/relays/kraken/fake-fill")
        self.assertEqual(status, 404)
        self.assertIn("FAKE_FILL_RELAYS", data["error"])

    async def test_invalid_body_is_rejected_without_dispatching(self) -> None:
        notifier = _notifier("a")
        self.relay.notifiers = [notifier]
        for body in (
            {},
            {"side": "hold"},
            {"side": "buy", "volume": 0},
            {"side": "buy", "price": -1},
            {"side": "buy", "unknown": 1},
            {"side": "buy", "execId": ""},
        ):
            status, data = await self._post(body)
            self.assertEqual(status, 400, body)
            self.assertIn("Invalid fake fill", data["error"])
        notifier.send.assert_not_called()

    async def test_body_must_be_json(self) -> None:
        resp = await self.client.post(_URL, data="not json", headers=_AUTH)
        self.assertEqual(resp.status, 400)

    async def test_requires_the_api_token(self) -> None:
        resp = await self.client.post(_URL, json={"side": "buy"})
        self.assertEqual(resp.status, 401)


class TestFakeFillOnTheLocalStackOutsideDebugMode(_FakeFillTestCase):
    env: dict[str, str] = {}  # noqa: RUF012 — DEBUG_WEBHOOK_PATH unset
    is_local_stack = True

    async def test_fill_goes_to_the_notifiers_own_destination(self) -> None:
        self.relay.notifiers = [WebhookNotifier(WebhookConfig(
            url="https://example.com/my-receiver", secret="s",
        ))]
        with patch(POST_TO_RECEIVER, return_value=receiver_answer()) as post:
            status, data = await self._post({"side": "buy", "execId": "FAKE-1"})
        self.assertEqual(status, 200, data)
        post.assert_called_once()
        self.assertEqual(post.call_args.args, ("https://example.com/my-receiver",))
        self.assertTrue(self._is_marked("FAKE-1"))


class TestFakeFillOnTheLocalStackInDebugMode(_FakeFillTestCase):
    is_local_stack = True

    async def test_fill_goes_to_the_debug_inbox(self) -> None:
        self.relay.notifiers = [WebhookNotifier(WebhookConfig(
            url="https://example.com/my-receiver", secret="s",
        ))]
        with patch(POST_TO_RECEIVER, return_value=receiver_answer()) as post:
            status, data = await self._post({"side": "buy"})
        self.assertEqual(status, 200, data)
        post.assert_called_once()
        self.assertEqual(post.call_args.args, ("http://debug:9000/debug/webhook/local-dev",))


class TestFakeFillOutsideDebugMode(_FakeFillTestCase):
    """Any stack but the local one, such as the droplet."""

    # No variable stands for the --local-stack argument, whatever its name.
    env: dict[str, str] = {  # noqa: RUF012 — DEBUG_WEBHOOK_PATH unset
        "LOCAL_STACK": "true", "IS_LOCAL_STACK": "true", "CLI_ENV": "local",
        "FAKE_FILL_RELAYS": "ibkr",
    }

    async def test_route_does_not_exist(self) -> None:
        """Without the debug inbox a made-up trade would reach real destinations."""
        notifier = _notifier("a")
        self.relay.notifiers = [notifier]
        resp = await self.client.post(_URL, json={"side": "buy"}, headers=_AUTH)
        self.assertEqual(resp.status, 404)
        notifier.send.assert_not_called()


class TestFakeFillRouteOfTheServer(unittest.IsolatedAsyncioTestCase):
    async def _has_route(self, start: Callable[[], Awaitable[web.Application]]) -> bool:
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "false"}), \
             patch("relay_core.routes.web.AppRunner") as runner, \
             patch("relay_core.routes.web.TCPSite") as site:
            os.environ.pop("DEBUG_WEBHOOK_PATH", None)
            runner.return_value.setup = AsyncMock()
            site.return_value.start = AsyncMock()
            await start()
        return _has_fake_fill_route(runner.call_args.args[0])

    async def test_exists_on_the_local_stack_only(self) -> None:
        self.assertTrue(await self._has_route(
            lambda: start_api_server([], is_local_stack=True),
        ))
        self.assertFalse(await self._has_route(
            lambda: start_api_server([], is_local_stack=False),
        ))

    async def test_does_not_exist_when_nobody_says_which_stack_it_is(self) -> None:
        self.assertFalse(await self._has_route(lambda: start_api_server([])))
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "false"}):
            os.environ.pop("DEBUG_WEBHOOK_PATH", None)
            self.assertFalse(_has_fake_fill_route(create_app([])))


class _SheetFakeFillTestCase(_FakeFillTestCase):
    """A relay whose only notifier writes to a Google Sheet, at once (it keeps 0 days)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.access = FakeSheetAccess()
        register_sheet_access(self.access)
        self.addCleanup(register_sheet_access, None)
        code_runs = patch(
            "relay_core.deliveries.trade_queue.code_runs.run_user_code", FakeCodeRuns(),
        )
        code_runs.start()
        self.addCleanup(code_runs.stop)
        inbox = patch(
            "relay_core.notifier.google_sheet.debug_rows.httpx.post",
            return_value=httpx.Response(200),
        )
        self.inbox_post = inbox.start()
        self.addCleanup(inbox.stop)
        self.relay.owner_id = _OWNER
        self.relay.records_deliveries = True
        self.relay.notifiers = [
            build_google_sheet_notifier(make_record(owner_id=_OWNER, keep_unsent_days=0)),
        ]

    async def _post_buy(self) -> int:
        resp = await self.client.post(
            _URL, json={"side": "buy", "orderId": "ORD-1"}, headers=_AUTH,
        )
        return resp.status


class TestFakeFillToASheetOnTheLocalStack(_SheetFakeFillTestCase):
    env: dict[str, str] = {}  # noqa: RUF012 — DEBUG_WEBHOOK_PATH unset
    is_local_stack = True

    async def test_it_is_written_to_the_sheet(self) -> None:
        self.assertEqual(await self._post_buy(), 200)
        self.assertEqual(self.access.rows, [["ORD-1", CELL]])
        self.inbox_post.assert_not_called()


class TestFakeFillToASheetOnTheDroplet(_SheetFakeFillTestCase):
    env: dict[str, str] = {}  # noqa: RUF012 — DEBUG_WEBHOOK_PATH unset

    async def test_nothing_is_written(self) -> None:
        self.assertEqual(await self._post_buy(), 404)
        self.assertEqual(self.access.prepared_for, [])


class TestFakeFillToASheetOnTheDropletInDebugMode(_SheetFakeFillTestCase):
    async def test_it_goes_to_the_debug_inbox(self) -> None:
        self.assertEqual(await self._post_buy(), 200)
        self.assertEqual(self.access.prepared_for, [])
        self.inbox_post.assert_called_once()
        self.assertEqual(
            self.inbox_post.call_args.args, ("http://debug:9000/debug/webhook/local-dev",),
        )


class TestBuildFakeFill(unittest.TestCase):
    def test_every_relay_has_a_source(self) -> None:
        for name in get_args(RelayName):
            [fill] = build_fake_fills(name, with_ids(FakeFillRequest(side=BuySell.BUY)))
            self.assertTrue(fill.source)
            self.assertEqual(fill.raw, {"fakeFill": True})
            self.assertTrue(fill.execId.startswith("FAKE-EXEC-"))
