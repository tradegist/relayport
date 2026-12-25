"""Unit tests for the console API's relays endpoint."""

import unittest

from relay_core import BrokerRelay
from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.test_support import ConsoleTestCase, make_relay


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


if __name__ == "__main__":
    unittest.main()
