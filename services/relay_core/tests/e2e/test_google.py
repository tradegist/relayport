"""Google accounts E2E — the endpoints of a stack without a Google client.

Nothing here calls Google: the test stack has no OAuth client. What is
checked is that the start creates the table, that the routes are served
behind the session, and that what the browser sends does not reach the logs.
"""

import subprocess

import httpx

from relay_core.tests.e2e.conftest import CONSOLE_API

_GOOGLE = f"{CONSOLE_API}/google"
_RELAYS_CONTAINER = "relayport-test-relays-1"


def test_google_accounts_need_a_session(anon_api: httpx.Client) -> None:
    resp = anon_api.get(f"{_GOOGLE}/connections")
    assert resp.status_code == 401


def test_no_account_is_connected(console_api: httpx.Client) -> None:
    resp = console_api.get(f"{_GOOGLE}/connections")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"connections": []}
    assert resp.headers["Cache-Control"] == "no-store"


def test_sign_in_is_refused_without_a_google_client(console_api: httpx.Client) -> None:
    resp = console_api.post(f"{_GOOGLE}/sign-in", json={"purpose": "choose_spreadsheet"})
    assert resp.status_code == 409, resp.text
    assert "not set up" in resp.json()["error"]


def test_missing_account_is_not_found(console_api: httpx.Client) -> None:
    resp = console_api.delete(f"{_GOOGLE}/connections/missing")
    assert resp.status_code == 404, resp.text


def test_access_log_has_no_query_and_no_referrer(console_api: httpx.Client) -> None:
    resp = console_api.get(
        f"{_GOOGLE}/connections", params={"code": "e2e-secret-code"},
        headers={"Referer": "https://trade.example.com/?code=e2e-secret-code"},
    )
    assert resp.status_code == 200, resp.text
    logs = subprocess.run(
        ["docker", "logs", "--since", "1m", _RELAYS_CONTAINER],
        capture_output=True, text=True, check=True,
    )
    lines = logs.stdout + logs.stderr
    assert f"GET {_GOOGLE}/connections 200" in lines
    assert "e2e-secret-code" not in lines
