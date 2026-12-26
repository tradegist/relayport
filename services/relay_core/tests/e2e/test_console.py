"""Web console E2E — login, notifier CRUD and a real test delivery.

Runs against the test stack, where docker-compose.test.yml turns the console
on. The stack's console-db volume outlives a run, so every test removes
what it creates and none depends on the store being empty.
"""

from collections.abc import Iterator

import httpx
import pytest

from relay_core.tests.e2e.conftest import (
    CONSOLE_API,
    CONSOLE_CSRF_HEADER,
    CONSOLE_PASSWORD,
    CONSOLE_USER,
    DEBUG_INBOX_PATH,
)

# Inside the stack the debug inbox is reached by its service name.
_INBOX_URL_IN_STACK = "http://debug:9000/debug/webhook/test-debug-path"
_SECRET = "e2e-signing-secret-0123456789"


def _notifier_body(name: str) -> dict[str, object]:
    return {
        "type": "webhook",
        "name": name,
        "enabled": True,
        "relays": ["ibkr"],
        "settings": {"url": _INBOX_URL_IN_STACK},
        "secrets": {"secret": _SECRET},
    }


@pytest.fixture
def notifier(console_api: httpx.Client) -> Iterator[dict[str, object]]:
    """A notifier that exists for one test and is deleted afterwards."""
    resp = console_api.post(f"{CONSOLE_API}/notifiers", json=_notifier_body("e2e notifier"))
    assert resp.status_code == 201, resp.text
    created: dict[str, object] = resp.json()
    try:
        yield created
    finally:
        console_api.delete(f"{CONSOLE_API}/notifiers/{created['id']}")


def test_console_requires_a_session(anon_api: httpx.Client) -> None:
    resp = anon_api.get(f"{CONSOLE_API}/notifiers")
    assert resp.status_code == 401
    assert resp.json() == {"error": "Not signed in"}


def test_api_token_does_not_open_the_console(api: httpx.Client) -> None:
    """The machine token for /relays/* is not a console credential."""
    resp = api.get(f"{CONSOLE_API}/notifiers")
    assert resp.status_code == 401


def test_wrong_password_is_rejected(anon_api: httpx.Client) -> None:
    resp = anon_api.post(
        f"{CONSOLE_API}/session",
        json={"signInName": CONSOLE_USER, "password": "definitely-not-the-password"},
        headers={CONSOLE_CSRF_HEADER: "1"},
    )
    assert resp.status_code == 401
    assert resp.json() == {"error": "Invalid user name or password"}
    assert "set-cookie" not in resp.headers


def test_unknown_user_name_is_rejected_like_a_wrong_password(anon_api: httpx.Client) -> None:
    resp = anon_api.post(
        f"{CONSOLE_API}/session",
        json={"signInName": "nobody", "password": CONSOLE_PASSWORD},
        headers={CONSOLE_CSRF_HEADER: "1"},
    )
    assert resp.status_code == 401
    assert resp.json() == {"error": "Invalid user name or password"}
    assert "set-cookie" not in resp.headers


def test_session_is_reported(console_api: httpx.Client) -> None:
    resp = console_api.get(f"{CONSOLE_API}/session")
    assert resp.status_code == 200
    assert resp.json()["authenticated"] is True


def test_env_notifier_was_imported_into_the_store(console_api: httpx.Client) -> None:
    """First boot imports the stack's env-defined webhook (NOTIFIERS=webhook).

    The stack sets no TARGET_WEBHOOK_URL — only DEBUG_WEBHOOK_PATH — so the
    imported notifier records the debug inbox it actually delivers to.
    """
    resp = console_api.get(f"{CONSOLE_API}/notifiers")
    assert resp.status_code == 200
    body = resp.json()
    assert body["debugOverrideActive"] is True
    imported = [n for n in body["notifiers"] if n["name"] == "Webhook"]
    assert len(imported) == 1, body["notifiers"]
    assert imported[0]["settings"]["url"] == _INBOX_URL_IN_STACK
    assert imported[0]["relays"] is None
    assert imported[0]["secrets"]["secret"]["isSet"] is True


def test_deliveries_db_is_readable_in_the_container(console_api: httpx.Client) -> None:
    """A null would mean the deliveries db file could not be opened on its volume.

    The stack has no trade source, so no delivery is recorded here: the
    summaries are present and hold only notifiers that exist.
    """
    resp = console_api.get(f"{CONSOLE_API}/notifiers")
    assert resp.status_code == 200
    body = resp.json()
    summaries = body["deliverySummaries"]
    assert isinstance(summaries, dict), body
    assert set(summaries) <= {n["id"] for n in body["notifiers"]}


def test_relays_are_listed(console_api: httpx.Client) -> None:
    resp = console_api.get(f"{CONSOLE_API}/relays")
    assert resp.status_code == 200
    # A relay defined in env: its env name is its id, its broker and its name.
    assert resp.json() == {"relays": [{"id": "ibkr", "broker": "ibkr", "name": "ibkr"}]}


def test_notifier_scoped_to_an_unknown_relay_is_refused(console_api: httpx.Client) -> None:
    body = _notifier_body("e2e-unknown-relay")
    body["relays"] = ["no-such-relay"]
    resp = console_api.post(f"{CONSOLE_API}/notifiers", json=body)
    assert resp.status_code == 400
    assert resp.json() == {"error": "Invalid request", "fields": {"relays.0": "Unknown relay"}}


def test_notifier_lifecycle(console_api: httpx.Client) -> None:
    created = console_api.post(f"{CONSOLE_API}/notifiers", json=_notifier_body("e2e lifecycle"))
    assert created.status_code == 201, created.text
    notifier_id = created.json()["id"]
    try:
        # The secret is write-only.
        assert _SECRET not in created.text
        assert created.json()["secrets"]["secret"] == {"isSet": True, "hint": _SECRET[-4:]}

        listed = console_api.get(f"{CONSOLE_API}/notifiers").json()["notifiers"]
        assert notifier_id in [n["id"] for n in listed]

        patched = console_api.patch(
            f"{CONSOLE_API}/notifiers/{notifier_id}",
            json={"type": "webhook", "name": "e2e renamed", "enabled": False},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["name"] == "e2e renamed"
        assert patched.json()["enabled"] is False

        fetched = console_api.get(f"{CONSOLE_API}/notifiers/{notifier_id}")
        assert fetched.json()["name"] == "e2e renamed"
    finally:
        deleted = console_api.delete(f"{CONSOLE_API}/notifiers/{notifier_id}")
    assert deleted.status_code == 204
    assert console_api.get(f"{CONSOLE_API}/notifiers/{notifier_id}").status_code == 404


def test_invalid_notifier_is_rejected_with_field_errors(console_api: httpx.Client) -> None:
    body = _notifier_body("e2e invalid")
    body["settings"] = {"url": "not-a-url"}
    resp = console_api.post(f"{CONSOLE_API}/notifiers", json=body)
    assert resp.status_code == 400
    assert "settings.url" in resp.json()["fields"]


def test_test_delivery_reaches_the_destination(
    console_api: httpx.Client,
    inbox_api: httpx.Client,
    notifier: dict[str, object],
) -> None:
    """A test delivery is a real, signed HTTP request carrying no trades."""
    inbox_api.delete(DEBUG_INBOX_PATH)

    resp = console_api.post(f"{CONSOLE_API}/notifiers/{notifier['id']}/test")
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["ok"] is True, result
    assert result["detail"] == "Delivered"

    inbox = inbox_api.get(DEBUG_INBOX_PATH).json()
    assert inbox["count"] == 1
    entry = inbox["payloads"][0]
    assert entry["payload"]["broker"] == "ibkr"
    assert entry["payload"]["relayId"] == "ibkr"
    assert entry["payload"]["data"] == []
    assert "test delivery" in entry["payload"]["errors"][0]
    headers = {k.lower(): v for k, v in entry["headers"].items()}
    assert headers["x-signature-256"].startswith("sha256=")

    inbox_api.delete(DEBUG_INBOX_PATH)

