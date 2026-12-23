"""Unit tests for the web console HTTP API (auth, notifier CRUD, live reload)."""

import asyncio
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import httpx
from aiohttp import ClientResponse, web
from aiohttp.test_utils import AioHTTPTestCase

from relay_core import BrokerRelay, PollerConfig
from relay_core.console.auth import (
    CONSOLE_API_PREFIX,
    CSRF_HEADER,
    MAX_LOGIN_ATTEMPTS,
    SESSION_COOKIE,
)
from relay_core.console.store import connect, list_notifiers
from relay_core.deliveries.recorder import PausedNotifier
from relay_core.deliveries.store import (
    DeliveryKey,
    SentDeliveryState,
    record_send_outcome,
)
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.notifier import notify
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.webhook import WebhookNotifier
from relay_core.routes import create_app
from shared import RelayName

_PASSWORD = "correct-horse-battery"
_SECRET = "0123456789abcdef-signing-key"
_URL = "https://example.com/hook"
_CSRF = {CSRF_HEADER: "1"}

_NOTIFIERS = f"{CONSOLE_API_PREFIX}/notifiers"
_SESSION = f"{CONSOLE_API_PREFIX}/session"


def _make_relay(name: str = "ibkr") -> BrokerRelay:
    config = PollerConfig(fetch=lambda: "<xml/>", parse=lambda _raw: ([], []), interval=600)
    relay = BrokerRelay(name=cast(RelayName, name), notifiers=[], poller_configs=[config])
    relay.poll_locks = [asyncio.Lock()]
    return relay


def _create_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "webhook",
        "name": "Prod hook",
        "enabled": True,
        "relays": None,
        "settings": {"url": _URL},
        "secrets": {"secret": _SECRET},
    }
    body.update(overrides)
    return body


class _ConsoleTestCase(AioHTTPTestCase):
    """Console enabled, a throwaway config store, and two relays."""

    relay_names: tuple[str, ...] = ("ibkr", "kraken")
    extra_env: dict[str, str] = {}  # noqa: RUF012 — read-only class-level test config

    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "console.db")
        self.deliveries_db_path = str(Path(tmp.name) / "deliveries.db")
        env = {
            "WEB_CONSOLE_ENABLED": "true",
            "CONSOLE_PASSWORD": _PASSWORD,
            "CONSOLE_DB_PATH": self.db_path,
            "DELIVERIES_DB_PATH": self.deliveries_db_path,
            "API_TOKEN": "test-token",
            **self.extra_env,
        }
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        if "DEBUG_WEBHOOK_PATH" not in env:
            os.environ.pop("DEBUG_WEBHOOK_PATH", None)
        self.relays = {name: _make_relay(name) for name in self.relay_names}
        await super().asyncSetUp()

    async def get_application(self) -> web.Application:
        return create_app(list(self.relays.values()))

    async def _login(self, password: str = _PASSWORD) -> dict[str, str]:
        """Log in and return the headers an authenticated request needs.

        The cookie is ``Secure``, so the test client's jar will not send it
        over plain HTTP — it is attached explicitly instead.
        """
        resp = await self.client.post(_SESSION, json={"password": password}, headers=_CSRF)
        self.assertEqual(resp.status, 200, await resp.text())
        token = resp.cookies[SESSION_COOKIE].value
        return {"Cookie": f"{SESSION_COOKIE}={token}", **_CSRF}

    async def _create(self, auth: dict[str, str], **overrides: Any) -> dict[str, Any]:
        resp = await self.client.post(_NOTIFIERS, json=_create_body(**overrides), headers=auth)
        self.assertEqual(resp.status, 201, await resp.text())
        created: dict[str, Any] = await resp.json()
        return created

    def _stored_count(self) -> int:
        with connect(self.db_path) as conn:
            return len(list_notifiers(conn))


# ── Flag off ─────────────────────────────────────────────────────────


class TestConsoleDisabled(AioHTTPTestCase):
    """With the flag off the console API does not exist."""

    async def get_application(self) -> web.Application:
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "false"}):
            return create_app([_make_relay()])

    async def test_console_routes_are_not_registered(self) -> None:
        for method, path in (("GET", _NOTIFIERS), ("POST", _SESSION), ("GET", _SESSION)):
            resp = await self.client.request(method, path, headers=_CSRF)
            self.assertEqual(resp.status, 404, f"{method} {path}")

    async def test_health_still_works(self) -> None:
        resp = await self.client.get("/health")
        self.assertEqual(resp.status, 200)


class TestConsoleStartupValidation(unittest.TestCase):
    """A bad console config stops the relay at boot, not at the first request."""

    def test_missing_password_fails_fast(self) -> None:
        env = {"WEB_CONSOLE_ENABLED": "true", "CONSOLE_PASSWORD": ""}
        with patch.dict(os.environ, env), self.assertRaises(SystemExit) as ctx:
            create_app([_make_relay()])
        self.assertIn("CONSOLE_PASSWORD", str(ctx.exception))

    def test_short_password_fails_fast(self) -> None:
        env = {"WEB_CONSOLE_ENABLED": "true", "CONSOLE_PASSWORD": "short"}
        with patch.dict(os.environ, env), self.assertRaises(SystemExit):
            create_app([_make_relay()])

    def test_invalid_flag_fails_fast(self) -> None:
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "maybe"}), \
             self.assertRaises(SystemExit):
            create_app([_make_relay()])


# ── Auth ─────────────────────────────────────────────────────────────


class TestAuth(_ConsoleTestCase):
    async def test_unauthenticated_request_is_rejected(self) -> None:
        resp = await self.client.get(_NOTIFIERS)
        self.assertEqual(resp.status, 401)
        self.assertEqual(await resp.json(), {"error": "Not signed in"})

    async def test_every_console_route_requires_a_session(self) -> None:
        routes = (
            ("GET", _SESSION), ("DELETE", _SESSION),
            ("GET", _NOTIFIERS), ("POST", _NOTIFIERS), ("POST", f"{_NOTIFIERS}/test"),
            ("GET", f"{_NOTIFIERS}/abc"), ("PATCH", f"{_NOTIFIERS}/abc"),
            ("DELETE", f"{_NOTIFIERS}/abc"), ("POST", f"{_NOTIFIERS}/abc/test"),
            ("GET", f"{CONSOLE_API_PREFIX}/relays"),
            ("GET", f"{CONSOLE_API_PREFIX}/not-a-route"),
        )
        for method, path in routes:
            resp = await self.client.request(method, path, headers=_CSRF, json={})
            self.assertEqual(resp.status, 401, f"{method} {path}")

    async def test_bearer_api_token_does_not_open_the_console(self) -> None:
        resp = await self.client.get(
            _NOTIFIERS, headers={"Authorization": "Bearer test-token"},
        )
        self.assertEqual(resp.status, 401)

    async def test_forged_cookie_is_rejected(self) -> None:
        resp = await self.client.get(
            _NOTIFIERS, headers={"Cookie": f"{SESSION_COOKIE}=forged-token"},
        )
        self.assertEqual(resp.status, 401)

    async def test_state_changing_request_without_csrf_header_is_rejected(self) -> None:
        auth = await self._login()
        cookie_only = {"Cookie": auth["Cookie"]}
        resp = await self.client.post(_NOTIFIERS, json=_create_body(), headers=cookie_only)
        self.assertEqual(resp.status, 403)
        self.assertEqual(self._stored_count(), 0)

    async def test_login_itself_needs_the_csrf_header(self) -> None:
        resp = await self.client.post(_SESSION, json={"password": _PASSWORD})
        self.assertEqual(resp.status, 403)

    async def test_wrong_password(self) -> None:
        resp = await self.client.post(_SESSION, json={"password": "nope"}, headers=_CSRF)
        self.assertEqual(resp.status, 401)
        self.assertEqual(await resp.json(), {"error": "Invalid password"})
        self.assertNotIn(SESSION_COOKIE, resp.cookies)

    async def test_login_sets_a_locked_down_cookie(self) -> None:
        resp = await self.client.post(_SESSION, json={"password": _PASSWORD}, headers=_CSRF)
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["authenticated"])
        self.assertRegex(body["expiresAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

        cookie = resp.cookies[SESSION_COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual(cookie["path"], "/console")
        self.assertEqual(cookie["max-age"], str(24 * 3600))
        # The token never appears in the response body.
        self.assertNotIn(cookie.value, json.dumps(body))

    async def test_session_endpoint_reports_the_session(self) -> None:
        auth = await self._login()
        resp = await self.client.get(_SESSION, headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertTrue((await resp.json())["authenticated"])

    async def test_logout_ends_the_session(self) -> None:
        auth = await self._login()
        resp = await self.client.delete(_SESSION, headers=auth)
        self.assertEqual(resp.status, 204)
        self.assertEqual(resp.cookies[SESSION_COOKIE].value, "")
        resp = await self.client.get(_NOTIFIERS, headers=auth)
        self.assertEqual(resp.status, 401)

    async def test_changing_the_password_logs_everyone_out(self) -> None:
        auth = await self._login()
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "a-brand-new-password"}):
            resp = await self.client.get(_NOTIFIERS, headers=auth)
        self.assertEqual(resp.status, 401)

    async def test_expired_session_is_rejected(self) -> None:
        auth = await self._login()
        with patch("relay_core.console.auth.time.time", return_value=4_102_444_800.0):
            resp = await self.client.get(_NOTIFIERS, headers=auth)
        self.assertEqual(resp.status, 401)

    async def test_password_removed_at_runtime_returns_500_not_access(self) -> None:
        """An empty configured password must never reach a comparison."""
        auth = await self._login()
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": ""}):
            resp = await self.client.get(_NOTIFIERS, headers=auth)
            self.assertEqual(resp.status, 500)
            self.assertEqual(await resp.json(), {"error": "Server misconfigured"})
            login = await self.client.post(_SESSION, json={"password": ""}, headers=_CSRF)
            self.assertEqual(login.status, 500)

    async def test_login_is_throttled_after_repeated_failures(self) -> None:
        for _ in range(MAX_LOGIN_ATTEMPTS):
            resp = await self.client.post(_SESSION, json={"password": "nope"}, headers=_CSRF)
            self.assertEqual(resp.status, 401)
        resp = await self.client.post(_SESSION, json={"password": "nope"}, headers=_CSRF)
        self.assertEqual(resp.status, 429)
        self.assertGreater(int(resp.headers["Retry-After"]), 0)
        # Even the right password waits out the lockout.
        resp = await self.client.post(_SESSION, json={"password": _PASSWORD}, headers=_CSRF)
        self.assertEqual(resp.status, 429)

    async def test_successful_login_resets_the_throttle(self) -> None:
        for _ in range(MAX_LOGIN_ATTEMPTS - 1):
            await self.client.post(_SESSION, json={"password": "nope"}, headers=_CSRF)
        await self._login()
        for _ in range(MAX_LOGIN_ATTEMPTS - 1):
            resp = await self.client.post(_SESSION, json={"password": "nope"}, headers=_CSRF)
            self.assertEqual(resp.status, 401)

    async def test_throttle_is_per_client(self) -> None:
        other = {**_CSRF, "X-Forwarded-For": "1.2.3.4"}
        for _ in range(MAX_LOGIN_ATTEMPTS):
            await self.client.post(_SESSION, json={"password": "nope"}, headers=other)
        blocked = await self.client.post(_SESSION, json={"password": _PASSWORD}, headers=other)
        self.assertEqual(blocked.status, 429)
        await self._login()  # a different client is unaffected

    async def test_malformed_login_body(self) -> None:
        resp = await self.client.post(_SESSION, data="not json", headers=_CSRF)
        self.assertEqual(resp.status, 400)
        resp = await self.client.post(_SESSION, json={"pass": "x"}, headers=_CSRF)
        self.assertEqual(resp.status, 400)

    async def test_relay_api_auth_is_unchanged(self) -> None:
        resp = await self.client.post("/relays/ibkr/poll/1")
        self.assertEqual(resp.status, 401)
        self.assertEqual(await resp.json(), {"error": "Unauthorized"})


# ── Notifier CRUD ────────────────────────────────────────────────────


class TestNotifierCrud(_ConsoleTestCase):
    async def test_empty_list(self) -> None:
        auth = await self._login()
        resp = await self.client.get(_NOTIFIERS, headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            await resp.json(),
            {"notifiers": [], "deliverySummaries": {}, "debugOverrideActive": False},
        )

    async def test_create_returns_view_without_secrets(self) -> None:
        auth = await self._login()
        resp = await self.client.post(
            _NOTIFIERS,
            json=_create_body(
                settings={"url": _URL, "headerName": "X-Custom"},
                secrets={"secret": _SECRET, "headerValue": "header-token-value-123"},
            ),
            headers=auth,
        )
        self.assertEqual(resp.status, 201)
        raw = await resp.text()
        self.assertNotIn(_SECRET, raw)
        self.assertNotIn("header-token-value-123", raw)

        view = json.loads(raw)
        self.assertEqual(view["type"], "webhook")
        self.assertEqual(view["name"], "Prod hook")
        self.assertEqual(view["settings"], {"url": _URL, "headerName": "X-Custom"})
        self.assertEqual(view["secrets"]["secret"], {"isSet": True, "hint": _SECRET[-4:]})
        self.assertEqual(view["secrets"]["headerValue"], {"isSet": True, "hint": "-123"})
        self.assertIsNone(view["relays"])
        self.assertEqual(view["createdAt"], view["updatedAt"])
        self.assertEqual(self._stored_count(), 1)

    async def test_list_and_get_never_return_secrets(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        for path in (_NOTIFIERS, f"{_NOTIFIERS}/{created['id']}"):
            resp = await self.client.get(path, headers=auth)
            self.assertEqual(resp.status, 200)
            self.assertNotIn(_SECRET, await resp.text())

    async def test_get_unknown_is_404(self) -> None:
        auth = await self._login()
        resp = await self.client.get(f"{_NOTIFIERS}/nope", headers=auth)
        self.assertEqual(resp.status, 404)
        self.assertEqual(await resp.json(), {"error": "Notifier not found"})

    async def test_update(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}",
            json={"name": "Renamed", "relays": ["kraken"]},
            headers=auth,
        )
        self.assertEqual(resp.status, 200)
        view = await resp.json()
        self.assertEqual(view["name"], "Renamed")
        self.assertEqual(view["relays"], ["kraken"])
        self.assertEqual(view["settings"]["url"], _URL)
        self.assertEqual(view["createdAt"], created["createdAt"])

    async def test_update_unknown_is_404(self) -> None:
        auth = await self._login()
        resp = await self.client.patch(f"{_NOTIFIERS}/nope", json={"name": "x"}, headers=auth)
        self.assertEqual(resp.status, 404)

    async def test_delete(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.delete(f"{_NOTIFIERS}/{created['id']}", headers=auth)
        self.assertEqual(resp.status, 204)
        self.assertEqual(self._stored_count(), 0)
        resp = await self.client.delete(f"{_NOTIFIERS}/{created['id']}", headers=auth)
        self.assertEqual(resp.status, 404)

    async def test_relays_endpoint_lists_configured_relays(self) -> None:
        auth = await self._login()
        resp = await self.client.get(f"{CONSOLE_API_PREFIX}/relays", headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            await resp.json(), {"relays": [{"name": "ibkr"}, {"name": "kraken"}]},
        )

    async def test_unexpected_failure_returns_generic_500(self) -> None:
        auth = await self._login()
        with patch(
            "relay_core.console.routes._list_sync",
            side_effect=RuntimeError("disk on fire at /data/config/console.db"),
        ), self.assertLogs("console.routes", level="ERROR"):
            resp = await self.client.get(_NOTIFIERS, headers=auth)
        self.assertEqual(resp.status, 500)
        self.assertEqual(await resp.json(), {"error": "Internal server error"})


class TestNotifierValidation(_ConsoleTestCase):
    async def _post(self, body: object) -> ClientResponse:
        auth = await self._login()
        return await self.client.post(_NOTIFIERS, json=body, headers=auth)

    async def _assert_field_error(self, body: dict[str, Any], field: str) -> dict[str, Any]:
        resp = await self._post(body)
        self.assertEqual(resp.status, 400, await resp.text())
        payload: dict[str, Any] = await resp.json()
        self.assertIn(field, payload["fields"])
        self.assertEqual(self._stored_count(), 0)
        return payload

    async def test_url_without_scheme(self) -> None:
        payload = await self._assert_field_error(
            _create_body(settings={"url": "example.com/hook"}), "settings.url",
        )
        self.assertEqual(
            payload["fields"]["settings.url"], "URL must start with http:// or https://",
        )

    async def test_url_with_unsupported_scheme(self) -> None:
        await self._assert_field_error(
            _create_body(settings={"url": "file:///etc/passwd"}), "settings.url",
        )

    async def test_blank_name(self) -> None:
        await self._assert_field_error(_create_body(name="   "), "name")

    async def test_unknown_relay(self) -> None:
        await self._assert_field_error(_create_body(relays=["atlantis"]), "relays.0")

    async def test_empty_relay_list(self) -> None:
        await self._assert_field_error(_create_body(relays=[]), "relays")

    async def test_missing_secret(self) -> None:
        await self._assert_field_error(_create_body(secrets={}), "secrets.secret")

    async def test_invalid_header_name(self) -> None:
        await self._assert_field_error(
            _create_body(settings={"url": _URL, "headerName": "Bad Header:"}),
            "settings.headerName",
        )

    async def test_header_value_with_newline_is_rejected(self) -> None:
        await self._assert_field_error(
            _create_body(
                settings={"url": _URL, "headerName": "X-Custom"},
                secrets={"secret": _SECRET, "headerValue": "a\r\nX-Injected: 1"},
            ),
            "secrets.headerValue",
        )

    async def test_header_value_with_non_ascii_is_rejected(self) -> None:
        """httpx encodes header values as ASCII, so every send would fail."""
        payload = await self._assert_field_error(
            _create_body(
                settings={"url": _URL, "headerName": "Authorization"},
                secrets={"secret": _SECRET, "headerValue": "Bearer café"},
            ),
            "secrets.headerValue",
        )
        self.assertEqual(
            payload["fields"]["secrets.headerValue"],
            "Header value must contain only ASCII characters",
        )
        self.assertNotIn("café", str(payload))

    async def test_patch_header_value_with_non_ascii_is_rejected(self) -> None:
        auth = await self._login()
        created = await self._create(auth, settings={"url": _URL, "headerName": "X-Custom"})
        resp = await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}",
            json={"secrets": {"headerValue": "tok\u00a0en"}},
            headers=auth,
        )
        self.assertEqual(resp.status, 400)
        self.assertIn("secrets.headerValue", (await resp.json())["fields"])

    async def test_url_with_invalid_port_is_rejected(self) -> None:
        for port in ("abc", "80:80", "99999", "0"):
            with self.subTest(port=port):
                payload = await self._assert_field_error(
                    _create_body(settings={"url": f"http://example.com:{port}/hook"}),
                    "settings.url",
                )
                self.assertEqual(
                    payload["fields"]["settings.url"],
                    "URL port must be a number from 1 to 65535",
                )

    async def test_url_with_unsendable_host_is_rejected(self) -> None:
        """Hosts httpx cannot build a request for (a pasted zero-width space
        or soft hyphen, a malformed IDNA label, a dotted address not IPv4),
        and hosts the socket layer cannot resolve (an empty DNS label, or one
        over 63 characters)."""
        for host in (
            "ex\u200bample.com",
            "ex\u00adample.com",
            "xn--",
            "999.1.1.1",
            "example..com",
            ".example.com",
            f"{'a' * 64}.example.com",
        ):
            with self.subTest(host=host):
                payload = await self._assert_field_error(
                    _create_body(settings={"url": f"https://{host}/hook"}),
                    "settings.url",
                )
                self.assertEqual(
                    payload["fields"]["settings.url"],
                    "URL host is not a valid host name or IP address",
                )

    async def test_url_with_international_host_ipv6_or_port_is_accepted(self) -> None:
        auth = await self._login()
        for url in (
            "https://café.example/hook",
            "https://xn--caf-dma.example:8443/hook",
            "https://hooks.example.com./hook",
            f"https://{'a' * 63}.example.com/hook",
            "http://[::1]:8080/hook",
            "http://[2001:db8:85a3::8a2e:370:7334]/hook",
            "http://127.0.0.1:8080/hook",
            "http://debug:9000/debug/webhook/abc",
        ):
            with self.subTest(url=url):
                created = await self._create(auth, settings={"url": url})
                self.assertEqual(created["settings"]["url"], url)

    async def test_unknown_type(self) -> None:
        await self._assert_field_error(_create_body(type="carrier-pigeon"), "type")

    async def test_unknown_field_is_rejected(self) -> None:
        await self._assert_field_error(_create_body(surprise=True), "surprise")

    async def test_rejected_input_is_never_echoed(self) -> None:
        """A validation error must not send the submitted secret back."""
        resp = await self._post(
            _create_body(secrets={"secret": _SECRET, "unknown": "also-secret-value"}),
        )
        self.assertEqual(resp.status, 400)
        raw = await resp.text()
        self.assertNotIn(_SECRET, raw)
        self.assertNotIn("also-secret-value", raw)

    async def test_body_must_be_json(self) -> None:
        auth = await self._login()
        resp = await self.client.post(_NOTIFIERS, data="{not json", headers=auth)
        self.assertEqual(resp.status, 400)
        self.assertEqual(await resp.json(), {"error": "Request body must be valid JSON"})

    async def test_body_is_required(self) -> None:
        auth = await self._login()
        resp = await self.client.post(_NOTIFIERS, headers=auth)
        self.assertEqual(resp.status, 400)

    async def test_patch_cannot_clear_the_signing_secret(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}", json={"secrets": {"secret": None}}, headers=auth,
        )
        self.assertEqual(resp.status, 400)
        self.assertIn("secrets", (await resp.json())["fields"])

    async def test_patch_null_for_a_required_field_is_rejected(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        for field in ("name", "enabled", "settings", "secrets"):
            with self.subTest(field=field):
                resp = await self.client.patch(
                    f"{_NOTIFIERS}/{created['id']}", json={field: None}, headers=auth,
                )
                self.assertEqual(resp.status, 400)
                self.assertEqual(
                    await resp.json(),
                    {"error": f"{field} cannot be null — omit it to keep the stored value"},
                )
        resp = await self.client.get(f"{_NOTIFIERS}/{created['id']}", headers=auth)
        self.assertEqual(await resp.json(), created)

    async def test_patch_field_errors_are_keyed_by_the_field_path(self) -> None:
        """No union-member names in the keys, and no extra 'should be None'."""
        auth = await self._login()
        created = await self._create(auth)
        cases = [
            ({"name": ""}, "name"),
            ({"enabled": "maybe"}, "enabled"),
            ({"settings": {"url": "ftp://example.com"}}, "settings.url"),
            ({"secrets": {"secret": ""}}, "secrets.secret"),
        ]
        for body, field in cases:
            with self.subTest(field=field):
                resp = await self.client.patch(
                    f"{_NOTIFIERS}/{created['id']}", json=body, headers=auth,
                )
                self.assertEqual(resp.status, 400)
                self.assertEqual(list((await resp.json())["fields"]), [field])

    async def test_patch_cannot_change_the_type(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}", json={"type": "webhook"}, headers=auth,
        )
        self.assertEqual(resp.status, 400)


# ── Live reload: the phase's acceptance test ─────────────────────────


def _payload() -> WebhookPayloadTrades:
    return WebhookPayloadTrades(relay="ibkr", data=[], errors=["x"])


def _sent_urls(mock_post: MagicMock) -> list[str]:
    return [call.args[0] for call in mock_post.call_args_list]


class TestLiveReload(_ConsoleTestCase):
    """A change made through the API redirects the next delivery, no restart."""

    def _notify(self, relay: str = "ibkr") -> None:
        """Dispatch the way the engines do — through the relay's live list."""
        notify(self.relays[relay].notifiers, _payload(), relay_name=relay)

    @patch("relay_core.notifier.log_payload")
    @patch("relay_core.notifier.webhook.httpx.post")
    async def test_create_update_disable_delete(
        self, mock_post: MagicMock, _audit: MagicMock,
    ) -> None:
        mock_post.return_value = MagicMock(status_code=200)
        auth = await self._login()
        self.assertEqual(self.relays["ibkr"].notifiers, [])

        # Create → the next delivery goes to the new destination.
        created = await self._create(auth, settings={"url": "https://example.com/first"})
        self._notify()
        self.assertEqual(_sent_urls(mock_post), ["https://example.com/first"])

        # Update the URL → the next delivery follows it.
        mock_post.reset_mock()
        resp = await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}",
            json={"settings": {"url": "https://example.com/second"}},
            headers=auth,
        )
        self.assertEqual(resp.status, 200)
        self._notify()
        self.assertEqual(_sent_urls(mock_post), ["https://example.com/second"])

        # Disable → nothing is sent.
        mock_post.reset_mock()
        await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}", json={"enabled": False}, headers=auth,
        )
        self.assertEqual(self.relays["ibkr"].notifiers, [])
        self._notify()
        mock_post.assert_not_called()

        # Re-enable, then delete → nothing is sent.
        await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}", json={"enabled": True}, headers=auth,
        )
        self.assertEqual(len(self.relays["ibkr"].notifiers), 1)
        await self.client.delete(f"{_NOTIFIERS}/{created['id']}", headers=auth)
        self.assertEqual(self.relays["ibkr"].notifiers, [])

    async def test_scope_decides_which_relays_deliver(self) -> None:
        auth = await self._login()
        created = await self._create(auth, relays=["kraken"])
        self.assertEqual(self.relays["ibkr"].notifiers, [])
        self.assertEqual(len(self.relays["kraken"].notifiers), 1)

        await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}", json={"relays": None}, headers=auth,
        )
        self.assertEqual(len(self.relays["ibkr"].notifiers), 1)
        self.assertEqual(len(self.relays["kraken"].notifiers), 1)

    async def test_two_notifiers_both_receive(self) -> None:
        auth = await self._login()
        await self._create(auth, name="A", settings={"url": "https://example.com/a"})
        await self._create(auth, name="B", settings={"url": "https://example.com/b"})
        notifiers = [cast(WebhookNotifier, n) for n in self.relays["ibkr"].notifiers]
        self.assertEqual(
            [n._url for n in notifiers], ["https://example.com/a", "https://example.com/b"],
        )
        self.assertEqual([n.display_name for n in notifiers], ["A", "B"])

    async def test_in_flight_list_is_not_mutated(self) -> None:
        """A poll cycle that already took its notifier list keeps it intact."""
        auth = await self._login()
        await self._create(auth)
        in_flight = self.relays["ibkr"].notifiers
        snapshot = list(in_flight)

        await self._create(auth, name="Second")

        self.assertEqual(in_flight, snapshot)
        self.assertIsNot(self.relays["ibkr"].notifiers, in_flight)
        self.assertEqual(len(self.relays["ibkr"].notifiers), 2)

    async def test_rejected_change_leaves_relays_untouched(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        before = self.relays["ibkr"].notifiers
        resp = await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}",
            json={"settings": {"url": "not-a-url"}},
            headers=auth,
        )
        self.assertEqual(resp.status, 400)
        self.assertIs(self.relays["ibkr"].notifiers, before)

    @patch("relay_core.notifier.log_payload")
    @patch("relay_core.notifier.webhook.httpx.post")
    async def test_secret_rotation_changes_the_signature(
        self, mock_post: MagicMock, _audit: MagicMock,
    ) -> None:
        mock_post.return_value = MagicMock(status_code=200)
        auth = await self._login()
        created = await self._create(auth)

        def signature_key() -> str:
            mock_post.reset_mock()
            self._notify()
            kwargs = mock_post.call_args.kwargs
            sent = kwargs["headers"]["X-Signature-256"]
            for key in (_SECRET, "rotated-secret-value"):
                digest = hmac.new(key.encode(), kwargs["content"].encode(), hashlib.sha256)
                if sent == f"sha256={digest.hexdigest()}":
                    return key
            return "unknown"

        self.assertEqual(signature_key(), _SECRET)

        # A patch that omits secrets keeps the stored one.
        await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}", json={"name": "Renamed"}, headers=auth,
        )
        self.assertEqual(signature_key(), _SECRET)

        await self.client.patch(
            f"{_NOTIFIERS}/{created['id']}",
            json={"secrets": {"secret": "rotated-secret-value"}},
            headers=auth,
        )
        self.assertEqual(signature_key(), "rotated-secret-value")

    async def test_concurrent_changes_all_land(self) -> None:
        auth = await self._login()
        names = [f"hook-{i}" for i in range(8)]
        responses = await asyncio.gather(*(
            self.client.post(_NOTIFIERS, json=_create_body(name=name), headers=auth)
            for name in names
        ))
        self.assertEqual([r.status for r in responses], [201] * len(names))
        self.assertEqual(self._stored_count(), len(names))
        live = sorted(n.display_name for n in self.relays["ibkr"].notifiers)
        self.assertEqual(live, sorted(names))


# ── Test delivery ────────────────────────────────────────────────────


class TestSendTestRoutes(_ConsoleTestCase):
    @patch("relay_core.notifier.webhook.httpx.post")
    async def test_unsaved_values_are_tested_without_being_stored(
        self, mock_post: MagicMock,
    ) -> None:
        mock_post.return_value = MagicMock(status_code=200)
        auth = await self._login()
        resp = await self.client.post(
            f"{_NOTIFIERS}/test", json=_create_body(relays=["kraken"]), headers=auth,
        )
        self.assertEqual(resp.status, 200)
        result = await resp.json()
        self.assertTrue(result["ok"])
        self.assertEqual(result["detail"], "Delivered")
        self.assertIsInstance(result["durationMs"], int)

        self.assertEqual(mock_post.call_args.args[0], _URL)
        body = json.loads(mock_post.call_args.kwargs["content"])
        self.assertEqual(body["data"], [])
        self.assertEqual(body["relay"], "kraken")
        # Nothing saved, nothing applied.
        self.assertEqual(self._stored_count(), 0)
        self.assertEqual(self.relays["kraken"].notifiers, [])

    @patch("relay_core.notifier.webhook.httpx.post")
    async def test_failed_delivery_is_a_200_with_ok_false(self, mock_post: MagicMock) -> None:
        request = httpx.Request("POST", _URL)
        mock_post.return_value = httpx.Response(
            403, json={"error": "quota exceeded"}, request=request,
        )
        auth = await self._login()
        resp = await self.client.post(f"{_NOTIFIERS}/test", json=_create_body(), headers=auth)
        self.assertEqual(resp.status, 200)
        result = await resp.json()
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 403", result["detail"])
        self.assertIn("quota exceeded", result["detail"])

    @patch("relay_core.notifier.webhook.httpx.post")
    async def test_invalid_unsaved_values_are_rejected_before_sending(
        self, mock_post: MagicMock,
    ) -> None:
        auth = await self._login()
        resp = await self.client.post(
            f"{_NOTIFIERS}/test", json=_create_body(settings={"url": "nope"}), headers=auth,
        )
        self.assertEqual(resp.status, 400)
        mock_post.assert_not_called()

    @patch("relay_core.notifier.webhook.httpx.post")
    async def test_saved_notifier_is_tested_with_its_stored_secret(
        self, mock_post: MagicMock,
    ) -> None:
        mock_post.return_value = MagicMock(status_code=200)
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.post(f"{_NOTIFIERS}/{created['id']}/test", headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertTrue((await resp.json())["ok"])

        kwargs = mock_post.call_args.kwargs
        expected = hmac.new(_SECRET.encode(), kwargs["content"].encode(), hashlib.sha256)
        self.assertEqual(kwargs["headers"]["X-Signature-256"], f"sha256={expected.hexdigest()}")

    @patch("relay_core.notifier.webhook.httpx.post")
    async def test_saved_notifier_can_be_tested_with_unsaved_edits(
        self, mock_post: MagicMock,
    ) -> None:
        """Editing the URL and testing must not require re-entering the secret."""
        mock_post.return_value = MagicMock(status_code=200)
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.post(
            f"{_NOTIFIERS}/{created['id']}/test",
            json={"settings": {"url": "https://example.com/edited"}},
            headers=auth,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(mock_post.call_args.args[0], "https://example.com/edited")

        # The stored notifier and the live one still point at the saved URL.
        resp = await self.client.get(f"{_NOTIFIERS}/{created['id']}", headers=auth)
        self.assertEqual((await resp.json())["settings"]["url"], _URL)
        live = cast(WebhookNotifier, self.relays["ibkr"].notifiers[0])
        self.assertEqual(live._url, _URL)

    async def test_testing_an_unknown_notifier_is_404(self) -> None:
        auth = await self._login()
        resp = await self.client.post(f"{_NOTIFIERS}/nope/test", headers=auth)
        self.assertEqual(resp.status, 404)


class TestDeliverySummaries(_ConsoleTestCase):
    def _record_delivery(
        self, delivery_id: str, notifier_id: str, state: SentDeliveryState, *, age_s: int,
    ) -> int:
        now = int(time.time()) - age_s
        retrying = state == "retrying"
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            record_send_outcome(
                conn, DeliveryKey(delivery_id=delivery_id, notifier_id=notifier_id),
                notifier_name="Prod hook", relay="ibkr", state=state, attempts=1,
                error=None if state == "delivered" else "HTTP 503", now=now,
                payload_json="{}" if retrying else None,
                next_attempt_at=now + 60 if retrying else None,
            )
        return now

    async def _summaries(self, auth: dict[str, str]) -> Any:
        resp = await self.client.get(_NOTIFIERS, headers=auth)
        self.assertEqual(resp.status, 200, await resp.text())
        return (await resp.json())["deliverySummaries"]

    async def test_notifier_without_deliveries_has_no_entry(self) -> None:
        auth = await self._login()
        await self._create(auth)
        self.assertEqual(await self._summaries(auth), {})

    async def test_summary_of_a_notifier(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        self._record_delivery("d1", notifier_id, "failed", age_s=3600)
        self._record_delivery("d2", notifier_id, "retrying", age_s=120)
        last_at = self._record_delivery("d3", notifier_id, "delivered", age_s=30)

        summary = (await self._summaries(auth))[notifier_id]
        self.assertEqual(summary, {
            "lastState": "delivered",
            "lastAt": datetime.fromtimestamp(last_at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "retryingCount": 1,
            "notDeliveredLast24hCount": 1,
        })

    async def test_deleted_notifier_is_left_out(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        self._record_delivery("d1", notifier_id, "delivered", age_s=30)
        self._record_delivery("d1", "deleted-notifier", "delivered", age_s=30)
        self.assertEqual(list(await self._summaries(auth)), [notifier_id])

    async def test_unreadable_deliveries_db_gives_null_and_the_list_still_loads(self) -> None:
        auth = await self._login()
        await self._create(auth)
        blocker = Path(self.deliveries_db_path).parent / "not-a-directory"
        blocker.write_text("x")
        with patch.dict(os.environ, {"DELIVERIES_DB_PATH": str(blocker / "deliveries.db")}), \
             self.assertLogs("console.routes", level="ERROR"):
            resp = await self.client.get(_NOTIFIERS, headers=auth)
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertIsNone(body["deliverySummaries"])
        self.assertEqual(len(body["notifiers"]), 1)


class TestLiveReloadOfPausedNotifiers(_ConsoleTestCase):
    async def test_pausing_moves_the_notifier_to_the_paused_list(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        self.assertEqual(self.relays["ibkr"].paused_notifiers, [])

        resp = await self.client.patch(
            f"{_NOTIFIERS}/{notifier_id}", json={"enabled": False}, headers=auth,
        )
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(self.relays["ibkr"].notifiers, [])
        self.assertEqual(
            self.relays["ibkr"].paused_notifiers,
            [PausedNotifier(id=notifier_id, name="Prod hook")],
        )

        resp = await self.client.delete(f"{_NOTIFIERS}/{notifier_id}", headers=auth)
        self.assertEqual(resp.status, 204)
        self.assertEqual(self.relays["ibkr"].paused_notifiers, [])


class TestDebugOverride(_ConsoleTestCase):
    extra_env = {"DEBUG_WEBHOOK_PATH": "abc"}  # noqa: RUF012 — read-only class-level test config

    async def test_list_reports_the_override(self) -> None:
        auth = await self._login()
        await self._create(auth)
        resp = await self.client.get(_NOTIFIERS, headers=auth)
        body = await resp.json()
        self.assertTrue(body["debugOverrideActive"])
        # The configured destination is still what the API shows...
        self.assertEqual(body["notifiers"][0]["settings"]["url"], _URL)
        # ...while deliveries go to the debug inbox.
        live = cast(WebhookNotifier, self.relays["ibkr"].notifiers[0])
        self.assertEqual(live._url, "http://debug:9000/debug/webhook/abc")


if __name__ == "__main__":
    unittest.main()
