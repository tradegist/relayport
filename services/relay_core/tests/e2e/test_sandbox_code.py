"""Latest trades and preview E2E — unsaved code through the real sandbox container.

The stack's ``ibkr`` relay is a real one, so a fake fill is not kept as its
latest trade. ``latest_trade`` stores one with the relay's own code, from
inside its container.
"""

import secrets
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from relay_core.tests.e2e.conftest import CONSOLE_API, run_compose, run_in_relays

_RELAY = f"{CONSOLE_API}/relays/ibkr"
_PREVIEW_TRADES = f"{CONSOLE_API}/sandbox-code/preview-trades"
_PREVIEW = f"{CONSOLE_API}/sandbox-code/preview"

_SAMPLES = ["stock_buy", "stock_sell", "option", "crypto"]

_STORE_LATEST_TRADE = """
import sys
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.users import get_admin, owner_id_of_user
from relay_core.deliveries.latest_trades import OwnedLatestTrades
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.encryption.keys import load_encryption_keys
from relay_core.encryption.loaded_key import set_loaded_key
from relay_core.relay_id import RelayId
from shared import Trade

set_loaded_key(load_encryption_keys().current)
with connect_console_db() as conn:
    admin = get_admin(conn)
trade = Trade(
    orderId="E2E1", symbol="E2ELATEST", assetClass="equity", side="sell", price=10, volume=3,
    cost=30, fee=1, fillCount=1, execIds=["E2E1"], timestamp="2026-01-02T03:04:05",
    source="flex", raw={"accountId": sys.argv[1]},
)
with connect_deliveries_db() as conn:
    print(OwnedLatestTrades(conn, owner_id_of_user(admin.id)).record_trade(
        RelayId("ibkr"), trade, executed_at=1767323045, is_made_up=False,
    ))
"""

# Prints whether its argument is readable in a file of the config volume.
_IS_READABLE = """
import pathlib, sys
files = [f for f in pathlib.Path("/data/config").rglob("*") if f.is_file()]
print(any(sys.argv[1].encode() in f.read_bytes() for f in files))
"""


def _keep_latest_trade(console_api: httpx.Client, keeps_latest_trade: bool) -> None:
    resp = console_api.patch(_RELAY, json={"keepsLatestTrade": keeps_latest_trade})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"id": "ibkr", "keepsLatestTrade": keeps_latest_trade}


def _get_relay(console_api: httpx.Client) -> dict[str, Any]:
    resp = console_api.get(_PREVIEW_TRADES)
    assert resp.status_code == 200, resp.text
    assert resp.headers["Cache-Control"] == "no-store"
    body = resp.json()
    assert [sample["name"] for sample in body["samples"]] == _SAMPLES
    [relay] = body["relays"]
    return dict(relay)


def _run_preview(
    console_api: httpx.Client, sandbox_code: str, relays: list[str] | None = None,
) -> dict[str, Any]:
    resp = console_api.post(_PREVIEW, json={"sandboxCode": sandbox_code, "relays": relays})
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


@pytest.fixture
def latest_trade(console_api: httpx.Client) -> Iterator[str]:
    """Store a latest trade. Gives the account number in its ``raw``, new on every run."""
    account = f"e2e-account-{secrets.token_hex(8)}"
    # Off and on again: the volume may hold a trade of an earlier run.
    _keep_latest_trade(console_api, False)
    _keep_latest_trade(console_api, True)
    try:
        assert run_in_relays("python", "-c", _STORE_LATEST_TRADE, account) == "True"
        yield account
    finally:
        _keep_latest_trade(console_api, False)
        _keep_latest_trade(console_api, True)


def test_session_is_required(anon_api: httpx.Client, api: httpx.Client) -> None:
    for client in (anon_api, api):
        assert client.get(_PREVIEW_TRADES).status_code == 401
        assert client.post(_PREVIEW, json={}).status_code in (401, 403)
        assert client.patch(_RELAY, json={}).status_code in (401, 403)


def test_latest_trade_is_stored_encrypted_and_deleted_when_turned_off(
    console_api: httpx.Client, latest_trade: str,
) -> None:
    [latest] = _get_relay(console_api)["latestTrades"]
    assert latest["isMadeUp"] is False
    assert latest["context"]["trade"]["raw"] == {"accountId": latest_trade}
    assert run_in_relays("python", "-c", _IS_READABLE, latest_trade) == "False"

    _keep_latest_trade(console_api, False)
    relay = _get_relay(console_api)
    assert (relay["keepsLatestTrade"], relay["latestTrades"]) == (False, [])
    # Nothing is stored while it is off.
    assert run_in_relays("python", "-c", _STORE_LATEST_TRADE, latest_trade) == "False"
    assert _get_relay(console_api)["latestTrades"] == []


def test_code_runs_on_the_samples_and_the_latest_trade(
    console_api: httpx.Client, latest_trade: str,
) -> None:
    code = (
        "const { trade, relay } = $context;\n"
        "return [trade.symbol, relay.broker, relay.id, trade.volume, trade.raw.accountId]"
    )
    body = _run_preview(console_api, code)
    assert (body["error"], body["leftOutTradeCount"]) == (None, 0)
    *samples, latest = body["results"]
    assert [result["trade"]["sampleName"] for result in samples] == _SAMPLES
    assert all(result["error"] is None for result in body["results"])
    assert latest["cells"] == ["E2ELATEST", "ibkr", "ibkr", -3, latest_trade]

    without_relays = _run_preview(console_api, code, relays=[])
    assert [r["trade"]["sampleName"] for r in without_relays["results"]] == _SAMPLES


def test_code_that_fails_and_no_trade_code_or_error_text_in_the_logs(
    console_api: httpx.Client, latest_trade: str,
) -> None:
    marker = f"e2e-marker-{secrets.token_hex(8)}"

    # It does not parse: one error, no row.
    body = _run_preview(console_api, f"const a = '{marker}';\nreturn [")
    assert body["results"] == []
    assert body["error"]["message"]

    # It fails on one sample only: the others have their row.
    body = _run_preview(
        console_api,
        f"if ($context.trade.assetClass === 'crypto') throw new Error('{marker}');\nreturn ['{marker}']",
    )
    errors = {r["trade"]["sampleName"]: r["error"] for r in body["results"]}
    crypto_error = errors.pop("crypto")
    assert marker in crypto_error["message"]
    assert set(errors.values()) == {None}

    # It runs out of time.
    body = _run_preview(console_api, f"const a = '{marker}'; while (true);")
    assert body["error"] is None
    assert len(body["results"]) == len(_SAMPLES) + 1
    for result in body["results"]:
        assert "took longer than" in result["error"]["message"]

    logs = run_compose("logs", "--no-color", "relays", "user_code_sandbox")
    # Proves that these are the logs of the runs above.
    assert "user_code_sandbox" in logs and "preview" in logs
    for text in (marker, latest_trade, "E2ELATEST", "took longer than"):
        assert text not in logs
