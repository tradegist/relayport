"""Fake-fill E2E — a real fill dispatch with one notifier failing.

The test stack runs in debug mode (DEBUG_WEBHOOK_PATH), so the fake-fill
route exists and every webhook goes to the debug inbox. A notifier is made
to fail by giving it the inbox's ``X-Debug-Respond-Status`` header.
"""

from collections.abc import Iterator

import httpx
import pytest

from relay_core.tests.e2e.conftest import CONSOLE_API, DEBUG_INBOX_PATH

_INBOX_URL_IN_STACK = "http://debug:9000/debug/webhook/test-debug-path"
_RESPOND_STATUS_HEADER = "X-Debug-Respond-Status"


@pytest.fixture
def failing_notifier(console_api: httpx.Client) -> Iterator[dict[str, object]]:
    """A notifier the debug inbox answers with 503, deleted after the test."""
    resp = console_api.post(f"{CONSOLE_API}/notifiers", json={
        "type": "webhook",
        "name": "e2e failing notifier",
        "enabled": True,
        "relays": ["ibkr"],
        "settings": {"url": _INBOX_URL_IN_STACK, "headerName": _RESPOND_STATUS_HEADER},
        "secrets": {"secret": "e2e-signing-secret-0123456789", "headerValue": "503"},
    })
    assert resp.status_code == 201, resp.text
    created: dict[str, object] = resp.json()
    try:
        yield created
    finally:
        console_api.delete(f"{CONSOLE_API}/notifiers/{created['id']}")


def _inbox_trades_with(inbox_api: httpx.Client, exec_id: str) -> list[dict[str, object]]:
    payloads = inbox_api.get(DEBUG_INBOX_PATH).json()["payloads"]
    return [
        trade
        for entry in payloads
        for trade in entry["payload"].get("data", [])
        if exec_id in trade["execIds"]
    ]


def test_fake_fill_requires_the_api_token(anon_api: httpx.Client) -> None:
    resp = anon_api.post("/relays/ibkr/fake-fill", json={"side": "buy"})
    assert resp.status_code == 401


def test_one_notifier_fails_and_the_other_gets_the_trade(
    api: httpx.Client,
    console_api: httpx.Client,
    inbox_api: httpx.Client,
    failing_notifier: dict[str, object],
) -> None:
    """The failed notifier is queued for retry; the healthy one is not held back."""
    inbox_api.delete(DEBUG_INBOX_PATH)

    resp = api.post(
        "/relays/ibkr/fake-fill",
        json={"side": "sell", "symbol": "E2EFAKE", "volume": 2, "price": 10},
    )
    assert resp.status_code == 200, resp.text
    exec_id = resp.json()["execId"]

    # The env-imported webhook (all relays) accepted it; the failing one was
    # rejected by the inbox, so nothing of it is captured.
    delivered = _inbox_trades_with(inbox_api, exec_id)
    assert len(delivered) >= 1
    assert delivered[0]["side"] == "sell"
    assert delivered[0]["volume"] == -2
    assert delivered[0]["cost"] == 20

    body = console_api.get(f"{CONSOLE_API}/notifiers").json()
    summaries = body["deliverySummaries"]
    failing = summaries[failing_notifier["id"]]
    assert failing["lastState"] == "retrying", failing
    assert failing["retryingCount"] == 1
    assert failing["notDeliveredLast24hCount"] == 0

    imported = next(n for n in body["notifiers"] if n["name"] == "Webhook")
    assert summaries[imported["id"]]["lastState"] == "delivered"

    # Marked processed: the same fill again is dropped by dedup, not re-sent.
    again = api.post(
        "/relays/ibkr/fake-fill",
        json={"side": "sell", "symbol": "E2EFAKE", "volume": 2, "price": 10,
              "execId": exec_id, "orderId": resp.json()["orderId"]},
    )
    assert again.status_code == 200, again.text
    assert len(_inbox_trades_with(inbox_api, exec_id)) == len(delivered)
