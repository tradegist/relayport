"""Unit tests for the console API's relays endpoints."""

import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from relay_core import BrokerRelay
from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.relays import MAX_RELAY_CHANGES_PER_MINUTE
from relay_core.console.test_support import ConsoleTestCase, make_relay
from relay_core.deliveries.latest_trades import OwnedLatestTrades
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.relay_id import RelayId
from shared import BuySell, Trade


class TestListRelays(ConsoleTestCase):
    async def test_relays_endpoint_lists_configured_relays(self) -> None:
        auth = await self._login()
        resp = await self.client.get(f"{CONSOLE_API_PREFIX}/relays", headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            await resp.json(),
            {"relays": [
                # A relay defined in env: its env name is its id, its broker and its name.
                {"id": "ibkr", "broker": "ibkr", "name": "ibkr"},
                {"id": "kraken", "broker": "kraken", "name": "kraken"},
            ]},
        )


class TestListRelaysOnOneBroker(ConsoleTestCase):
    def make_relays(self) -> dict[str, BrokerRelay]:
        return {
            "ibkr": make_relay("ibkr"),
            "3f9c2a7d": make_relay("3f9c2a7d", broker="ibkr", name="Second account"),
        }

    async def test_each_relay_is_listed_with_its_own_id_and_name(self) -> None:
        auth = await self._login()
        resp = await self.client.get(f"{CONSOLE_API_PREFIX}/relays", headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            await resp.json(),
            {"relays": [
                {"id": "ibkr", "broker": "ibkr", "name": "ibkr"},
                {"id": "3f9c2a7d", "broker": "ibkr", "name": "Second account"},
            ]},
        )


class TestKeepsLatestTrade(ConsoleTestCase):
    # The session check answers before the route, without the header.
    expected_cache_control: str | None = "no-store"

    def _store_trade(self) -> bool:
        trade = Trade(
            source="flex", symbol="AAPL", assetClass="equity", side=BuySell.BUY,
            volume=1, price=100, cost=100, fee=0, orderId="ORD1",
            timestamp="2026-01-02T10:00:00", execIds=["TX1"], fillCount=1, raw={},
        )
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            return OwnedLatestTrades(conn, self.admin_owner_id).record_trade(
                RelayId("ibkr"), trade, executed_at=100, is_made_up=False,
            )

    def _stored_count(self) -> int:
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            return len(OwnedLatestTrades(conn, self.admin_owner_id).list_latest_trades())

    async def _change(
        self, body: Any, *, relay_id: str = "ibkr", auth: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        resp = await self.client.patch(
            f"{CONSOLE_API_PREFIX}/relays/{relay_id}", json=body,
            headers=await self._login() if auth is None else auth,
        )
        self.assertEqual(resp.headers.get("Cache-Control"), self.expected_cache_control)
        self.retry_after = resp.headers.get("Retry-After")
        data: dict[str, Any] = await resp.json()
        return resp.status, data

    async def test_turning_off_deletes_and_turning_on_keeps_again(self) -> None:
        self.assertTrue(self._store_trade())
        status, body = await self._change({"keepsLatestTrade": False})
        self.assertEqual((status, body), (200, {"id": "ibkr", "keepsLatestTrade": False}))
        self.assertEqual(self._stored_count(), 0)
        self.assertFalse(self._store_trade())

        status, body = await self._change({"keepsLatestTrade": True})
        self.assertEqual((status, body), (200, {"id": "ibkr", "keepsLatestTrade": True}))
        self.assertTrue(self._store_trade())

    async def test_only_true_or_false_is_accepted(self) -> None:
        self._store_trade()
        for body in ({}, {"keepsLatestTrade": None}, {"keepsLatestTrade": 0},
                     {"keepsLatestTrade": "off"}, {"keepsLatestTrade": False, "name": "x"}):
            status, _ = await self._change(body)
            self.assertEqual(status, 400, body)
        self.assertEqual(self._stored_count(), 1)

    async def test_unknown_relay(self) -> None:
        status, body = await self._change({"keepsLatestTrade": False}, relay_id="missing")
        self.assertEqual((status, body), (404, {"error": "Relay not found"}))

    async def test_session_and_csrf_header_are_required(self) -> None:
        auth = await self._login()
        self.expected_cache_control = None
        status, _ = await self._change({"keepsLatestTrade": False}, auth={
            "Authorization": "Bearer test-token", "X-RelayPort-Console": "1",
        })
        self.assertEqual(status, 401)
        status, _ = await self._change(
            {"keepsLatestTrade": False}, auth={"Cookie": auth["Cookie"]},
        )
        self.assertEqual(status, 403)

    async def test_changes_per_minute_are_limited(self) -> None:
        auth = await self._login()
        with patch("relay_core.console.api.time.monotonic", return_value=1000.0):
            for _ in range(MAX_RELAY_CHANGES_PER_MINUTE):
                status, _body = await self._change({"keepsLatestTrade": True}, auth=auth)
                self.assertEqual(status, 200)
            status, _body = await self._change({"keepsLatestTrade": False}, auth=auth)
        self.assertEqual((status, self.retry_after), (429, "60"))

    async def test_setting_that_cannot_be_stored_is_not_reported_as_done(self) -> None:
        auth = await self._login()
        Path(self.deliveries_db_path).write_bytes(b"not a database" * 100)
        with self.assertLogs("console.api", level="ERROR"):
            status, _ = await self._change({"keepsLatestTrade": False}, auth=auth)
        self.assertEqual(status, 500)


if __name__ == "__main__":
    unittest.main()
