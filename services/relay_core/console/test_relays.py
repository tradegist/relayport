"""Unit tests for the console API's relays endpoint."""

import unittest

from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.test_support import ConsoleTestCase


class TestListRelays(ConsoleTestCase):
    async def test_relays_endpoint_lists_configured_relays(self) -> None:
        auth = await self._login()
        resp = await self.client.get(f"{CONSOLE_API_PREFIX}/relays", headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            await resp.json(), {"relays": [{"name": "ibkr"}, {"name": "kraken"}]},
        )


if __name__ == "__main__":
    unittest.main()
