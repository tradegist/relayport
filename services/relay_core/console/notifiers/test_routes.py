"""Unit tests for the console API's notifier endpoints (CRUD, live reload, test delivery)."""

import asyncio
import hashlib
import hmac
import json
import os
import threading
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

from aiohttp import ClientResponse

from relay_core import BrokerRelay
from relay_core.console.test_support import (
    NOTIFIERS_PATH,
    SIGNING_SECRET,
    WEBHOOK_URL,
    ConsoleTestCase,
    create_body,
    make_relay,
)
from relay_core.console_db.connection import connect
from relay_core.deliveries.recorder import PausedNotifier
from relay_core.deliveries.store import DeliveryKey, OwnedDeliveries, SentDeliveryState
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.notifier import notify
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.webhook.exchange import ReceiverAnswer
from relay_core.notifier.webhook.notifier import WebhookNotifier
from relay_core.notifier.webhook.test_support import POST_TO_RECEIVER, receiver_answer
from relay_core.relay_id import RelayId

_IBKR = RelayId("ibkr")


class TestNotifierCrud(ConsoleTestCase):
    async def test_empty_list(self) -> None:
        auth = await self._login()
        resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            await resp.json(),
            {
                "notifiers": [], "deliverySummaries": {}, "availableTypes": ["webhook"],
                "debugOverrideActive": False,
            },
        )

    async def test_create_returns_view_without_secrets(self) -> None:
        auth = await self._login()
        resp = await self.client.post(
            NOTIFIERS_PATH,
            json=create_body(
                settings={"url": WEBHOOK_URL, "headerName": "X-Custom"},
                secrets={"secret": SIGNING_SECRET, "headerValue": "header-token-value-123"},
            ),
            headers=auth,
        )
        self.assertEqual(resp.status, 201)
        raw = await resp.text()
        self.assertNotIn(SIGNING_SECRET, raw)
        self.assertNotIn("header-token-value-123", raw)

        view = json.loads(raw)
        self.assertEqual(view["type"], "webhook")
        self.assertEqual(view["name"], "Prod hook")
        self.assertEqual(view["settings"], {"url": WEBHOOK_URL, "headerName": "X-Custom"})
        self.assertEqual(view["secrets"]["secret"], {"isSet": True, "hint": SIGNING_SECRET[-4:]})
        self.assertEqual(view["secrets"]["headerValue"], {"isSet": True, "hint": "-123"})
        self.assertIsNone(view["relays"])
        self.assertEqual(view["createdAt"], view["updatedAt"])
        self.assertEqual(self._stored_count(), 1)

    async def test_list_and_get_never_return_secrets(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        for path in (NOTIFIERS_PATH, f"{NOTIFIERS_PATH}/{created['id']}"):
            resp = await self.client.get(path, headers=auth)
            self.assertEqual(resp.status, 200)
            self.assertNotIn(SIGNING_SECRET, await resp.text())

    async def test_get_unknown_is_404(self) -> None:
        auth = await self._login()
        resp = await self.client.get(f"{NOTIFIERS_PATH}/nope", headers=auth)
        self.assertEqual(resp.status, 404)
        self.assertEqual(await resp.json(), {"error": "Notifier not found"})

    async def test_update(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}",
            json={"type": "webhook", "name": "Renamed", "relays": ["kraken"]},
            headers=auth,
        )
        self.assertEqual(resp.status, 200)
        view = await resp.json()
        self.assertEqual(view["name"], "Renamed")
        self.assertEqual(view["relays"], ["kraken"])
        self.assertEqual(view["settings"]["url"], WEBHOOK_URL)
        self.assertEqual(view["createdAt"], created["createdAt"])

    async def test_update_unknown_is_404(self) -> None:
        auth = await self._login()
        resp = await self.client.patch(f"{NOTIFIERS_PATH}/nope", json={"type": "webhook", "name": "x"}, headers=auth)
        self.assertEqual(resp.status, 404)

    async def test_delete(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.delete(f"{NOTIFIERS_PATH}/{created['id']}", headers=auth)
        self.assertEqual(resp.status, 204)
        self.assertEqual(self._stored_count(), 0)
        resp = await self.client.delete(f"{NOTIFIERS_PATH}/{created['id']}", headers=auth)
        self.assertEqual(resp.status, 404)

    async def test_unexpected_failure_returns_generic_500(self) -> None:
        auth = await self._login()
        with patch(
            "relay_core.console.notifiers.routes._list_sync",
            side_effect=RuntimeError("disk on fire at /data/config/console.db"),
        ), self.assertLogs("console.api", level="ERROR"):
            resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 500)
        self.assertEqual(await resp.json(), {"error": "Internal server error"})


class TestNotifierValidation(ConsoleTestCase):
    async def _post(self, body: object) -> ClientResponse:
        auth = await self._login()
        return await self.client.post(NOTIFIERS_PATH, json=body, headers=auth)

    async def _assert_field_error(self, body: dict[str, Any], field: str) -> dict[str, Any]:
        resp = await self._post(body)
        self.assertEqual(resp.status, 400, await resp.text())
        payload: dict[str, Any] = await resp.json()
        self.assertIn(field, payload["fields"])
        self.assertEqual(self._stored_count(), 0)
        return payload

    async def test_url_without_scheme(self) -> None:
        payload = await self._assert_field_error(
            create_body(settings={"url": "example.com/hook"}), "settings.url",
        )
        self.assertEqual(
            payload["fields"]["settings.url"], "URL must start with http:// or https://",
        )

    async def test_url_with_unsupported_scheme(self) -> None:
        await self._assert_field_error(
            create_body(settings={"url": "file:///etc/passwd"}), "settings.url",
        )

    async def test_blank_name(self) -> None:
        await self._assert_field_error(create_body(name="   "), "name")

    async def test_name_of_another_notifier_of_the_type_is_refused(self) -> None:
        auth = await self._login()
        await self._create(auth, name="Prod hook")
        for name in ("Prod hook", "  prod HOOK "):
            with self.subTest(name=name):
                resp = await self.client.post(
                    NOTIFIERS_PATH, json=create_body(name=name), headers=auth,
                )
                self.assertEqual(resp.status, 400)
                self.assertEqual((await resp.json())["fields"], {
                    "name": "Another notifier of this type has this name",
                })
        self.assertEqual(self._stored_count(), 1)

    async def test_rename_to_the_name_of_another_notifier_is_refused(self) -> None:
        auth = await self._login()
        await self._create(auth, name="Prod hook")
        backup = await self._create(auth, name="Backup hook")
        path = f"{NOTIFIERS_PATH}/{backup['id']}"
        resp = await self.client.patch(
            path, json={"type": "webhook", "name": "prod hook"}, headers=auth,
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(list((await resp.json())["fields"]), ["name"])
        stored = await (await self.client.get(path, headers=auth)).json()
        self.assertEqual(stored["name"], "Backup hook")

    async def test_notifier_keeps_its_own_name_and_can_change_its_capitals(self) -> None:
        auth = await self._login()
        created = await self._create(auth, name="Prod hook")
        path = f"{NOTIFIERS_PATH}/{created['id']}"
        for name in ("Prod hook", "PROD Hook"):
            resp = await self.client.patch(
                path, json={"type": "webhook", "name": name, "enabled": False}, headers=auth,
            )
            self.assertEqual(resp.status, 200, await resp.text())
            self.assertEqual((await resp.json())["name"], name)

    async def test_notifiers_that_already_share_a_name_can_still_be_saved(self) -> None:
        auth = await self._login()
        await self._create(auth, name="Prod hook")
        twin = await self._create(auth, name="Other hook")
        with connect(self.db_path) as conn:
            conn.execute("UPDATE notifiers SET name = 'Prod hook' WHERE id = ?", (twin["id"],))
            conn.commit()
        path = f"{NOTIFIERS_PATH}/{twin['id']}"
        resp = await self.client.patch(
            path, json={"type": "webhook", "name": "Prod hook", "enabled": False}, headers=auth,
        )
        self.assertEqual(resp.status, 200, await resp.text())
        # A new name still has to be free.
        await self._create(auth, name="Third hook")
        resp = await self.client.patch(
            path, json={"type": "webhook", "name": "Third hook"}, headers=auth,
        )
        self.assertEqual(resp.status, 400)

    async def test_name_in_use_is_refused_inside_the_transaction_too(self) -> None:
        auth = await self._login()
        await self._create(auth, name="Prod hook")
        other = await self._create(auth, name="Other hook")
        # As when another request stored the name after the first look.
        with patch("relay_core.console.notifiers.routes._reject_name_in_use_sync"):
            created = await self.client.post(NOTIFIERS_PATH, json=create_body(), headers=auth)
            renamed = await self.client.patch(
                f"{NOTIFIERS_PATH}/{other['id']}",
                json={"type": "webhook", "name": "Prod hook"}, headers=auth,
            )
        self.assertEqual((created.status, renamed.status), (400, 400))
        self.assertEqual(self._stored_count(), 2)

    async def test_unknown_relay(self) -> None:
        await self._assert_field_error(create_body(relays=["atlantis"]), "relays.0")

    async def test_empty_relay_list(self) -> None:
        await self._assert_field_error(create_body(relays=[]), "relays")

    async def test_missing_secret(self) -> None:
        await self._assert_field_error(create_body(secrets={}), "secrets.secret")

    async def test_invalid_header_name(self) -> None:
        await self._assert_field_error(
            create_body(settings={"url": WEBHOOK_URL, "headerName": "Bad Header:"}),
            "settings.headerName",
        )

    async def test_header_value_with_newline_is_rejected(self) -> None:
        await self._assert_field_error(
            create_body(
                settings={"url": WEBHOOK_URL, "headerName": "X-Custom"},
                secrets={"secret": SIGNING_SECRET, "headerValue": "a\r\nX-Injected: 1"},
            ),
            "secrets.headerValue",
        )

    async def test_header_value_with_non_ascii_is_rejected(self) -> None:
        """httpx encodes header values as ASCII, so every send would fail."""
        payload = await self._assert_field_error(
            create_body(
                settings={"url": WEBHOOK_URL, "headerName": "Authorization"},
                secrets={"secret": SIGNING_SECRET, "headerValue": "Bearer café"},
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
        created = await self._create(auth, settings={"url": WEBHOOK_URL, "headerName": "X-Custom"})
        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}",
            json={"type": "webhook", "secrets": {"headerValue": "tok\u00a0en"}},
            headers=auth,
        )
        self.assertEqual(resp.status, 400)
        self.assertIn("secrets.headerValue", (await resp.json())["fields"])

    async def test_url_with_invalid_port_is_rejected(self) -> None:
        for port in ("abc", "80:80", "99999", "0"):
            with self.subTest(port=port):
                payload = await self._assert_field_error(
                    create_body(settings={"url": f"http://example.com:{port}/hook"}),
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
                    create_body(settings={"url": f"https://{host}/hook"}),
                    "settings.url",
                )
                self.assertEqual(
                    payload["fields"]["settings.url"],
                    "URL host is not a valid host name or IP address",
                )

    async def test_url_with_international_host_ipv6_or_port_is_accepted(self) -> None:
        auth = await self._login()
        for number, url in enumerate((
            "https://café.example/hook",
            "https://xn--caf-dma.example:8443/hook",
            "https://hooks.example.com./hook",
            f"https://{'a' * 63}.example.com/hook",
            "http://[::1]:8080/hook",
            "http://[2001:db8:85a3::8a2e:370:7334]/hook",
            "http://127.0.0.1:8080/hook",
            "http://debug:9000/debug/webhook/abc",
        )):
            with self.subTest(url=url):
                created = await self._create(auth, name=f"Hook {number}", settings={"url": url})
                self.assertEqual(created["settings"]["url"], url)

    async def test_unknown_type(self) -> None:
        await self._assert_field_error(create_body(type="carrier-pigeon"), "type")

    async def test_unknown_field_is_rejected(self) -> None:
        await self._assert_field_error(create_body(surprise=True), "surprise")

    async def test_rejected_input_is_never_echoed(self) -> None:
        """A validation error must not send the submitted secret back."""
        resp = await self._post(
            create_body(secrets={"secret": SIGNING_SECRET, "unknown": "also-secret-value"}),
        )
        self.assertEqual(resp.status, 400)
        raw = await resp.text()
        self.assertNotIn(SIGNING_SECRET, raw)
        self.assertNotIn("also-secret-value", raw)

    async def test_body_must_be_json(self) -> None:
        auth = await self._login()
        resp = await self.client.post(NOTIFIERS_PATH, data="{not json", headers=auth)
        self.assertEqual(resp.status, 400)
        self.assertEqual(await resp.json(), {"error": "Request body must be valid JSON"})

    async def test_body_is_required(self) -> None:
        auth = await self._login()
        resp = await self.client.post(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 400)

    async def test_patch_cannot_clear_the_signing_secret(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", "secrets": {"secret": None}}, headers=auth,
        )
        self.assertEqual(resp.status, 400)
        self.assertIn("secrets", (await resp.json())["fields"])

    async def test_patch_null_for_a_required_field_is_rejected(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        for field in ("name", "enabled", "settings", "secrets"):
            with self.subTest(field=field):
                resp = await self.client.patch(
                    f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", field: None}, headers=auth,
                )
                self.assertEqual(resp.status, 400)
                self.assertEqual(
                    await resp.json(),
                    {"error": f"{field} cannot be null — omit it to keep the stored value"},
                )
        resp = await self.client.get(f"{NOTIFIERS_PATH}/{created['id']}", headers=auth)
        self.assertEqual(await resp.json(), created)

    async def test_patch_field_errors_are_keyed_by_the_field_path(self) -> None:
        """No union-member names in the keys, and no extra 'should be None'."""
        auth = await self._login()
        created = await self._create(auth)
        cases: list[tuple[dict[str, Any], str]] = [
            ({"name": ""}, "name"),
            ({"enabled": "maybe"}, "enabled"),
            ({"settings": {"url": "ftp://example.com"}}, "settings.url"),
            ({"secrets": {"secret": ""}}, "secrets.secret"),
        ]
        for body, field in cases:
            with self.subTest(field=field):
                resp = await self.client.patch(
                    f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", **body},
                    headers=auth,
                )
                self.assertEqual(resp.status, 400)
                self.assertEqual(list((await resp.json())["fields"]), [field])

    async def test_patch_must_name_the_type(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        path = f"{NOTIFIERS_PATH}/{created['id']}"
        cases: list[tuple[dict[str, Any], str]] = [
            ({"name": "Renamed"}, "Field required"),
            ({"type": None, "name": "Renamed"}, "Input should be 'webhook' or 'google_sheet'"),
            ({"type": "telegraph", "name": "Renamed"}, "Input should be 'webhook' or 'google_sheet'"),
            ({"type": ["webhook"], "name": "Renamed"}, "Input should be 'webhook' or 'google_sheet'"),
        ]
        for body, message in cases:
            for resp in (
                await self.client.patch(path, json=body, headers=auth),
                await self.client.post(f"{path}/test", json=body, headers=auth),
            ):
                with self.subTest(body=body, url=resp.url):
                    self.assertEqual(resp.status, 400)
                    self.assertEqual(
                        await resp.json(),
                        {"error": "Invalid request", "fields": {"type": message}},
                    )
        resp = await self.client.get(path, headers=auth)
        self.assertEqual(await resp.json(), created)

    async def test_patch_with_only_the_type_changes_no_setting(self) -> None:
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook"}, headers=auth,
        )
        self.assertEqual(resp.status, 200)
        view = await resp.json()
        self.assertEqual({**view, "updatedAt": ""}, {**created, "updatedAt": ""})


def _payload() -> WebhookPayloadTrades:
    return WebhookPayloadTrades(broker="ibkr", relayId="ibkr", data=[], errors=["x"])


def _sent_urls(mock_post: MagicMock) -> list[str]:
    return [call.args[0] for call in mock_post.call_args_list]


class TestLiveReload(ConsoleTestCase):
    """A change made through the API redirects the next delivery, no restart."""

    def _notify(self, relay: str = "ibkr") -> None:
        """Dispatch the way the engines do — through the relay's live list."""
        notify(
            self.relays[relay].notifiers, _payload(),
            relay_id=self.relays[relay].id, owner_id=self.relays[relay].owner_id,
        )

    @patch("relay_core.notifier.log_payload")
    @patch(POST_TO_RECEIVER)
    async def test_create_update_disable_delete(
        self, mock_post: MagicMock, _audit: MagicMock,
    ) -> None:
        mock_post.return_value = receiver_answer()
        auth = await self._login()
        self.assertEqual(self.relays["ibkr"].notifiers, [])

        # Create → the next delivery goes to the new destination.
        created = await self._create(auth, settings={"url": "https://example.com/first"})
        self._notify()
        self.assertEqual(_sent_urls(mock_post), ["https://example.com/first"])

        # Update the URL → the next delivery follows it.
        mock_post.reset_mock()
        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}",
            json={"type": "webhook", "settings": {"url": "https://example.com/second"}},
            headers=auth,
        )
        self.assertEqual(resp.status, 200)
        self._notify()
        self.assertEqual(_sent_urls(mock_post), ["https://example.com/second"])

        # Disable → nothing is sent.
        mock_post.reset_mock()
        await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", "enabled": False}, headers=auth,
        )
        self.assertEqual(self.relays["ibkr"].notifiers, [])
        self._notify()
        mock_post.assert_not_called()

        # Re-enable, then delete → nothing is sent.
        await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", "enabled": True}, headers=auth,
        )
        self.assertEqual(len(self.relays["ibkr"].notifiers), 1)
        await self.client.delete(f"{NOTIFIERS_PATH}/{created['id']}", headers=auth)
        self.assertEqual(self.relays["ibkr"].notifiers, [])

    async def test_scope_decides_which_relays_deliver(self) -> None:
        auth = await self._login()
        created = await self._create(auth, relays=["kraken"])
        self.assertEqual(self.relays["ibkr"].notifiers, [])
        self.assertEqual(len(self.relays["kraken"].notifiers), 1)

        await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", "relays": None}, headers=auth,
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
            f"{NOTIFIERS_PATH}/{created['id']}",
            json={"type": "webhook", "settings": {"url": "not-a-url"}},
            headers=auth,
        )
        self.assertEqual(resp.status, 400)
        self.assertIs(self.relays["ibkr"].notifiers, before)

    @patch("relay_core.notifier.log_payload")
    @patch(POST_TO_RECEIVER)
    async def test_secret_rotation_changes_the_signature(
        self, mock_post: MagicMock, _audit: MagicMock,
    ) -> None:
        mock_post.return_value = receiver_answer()
        auth = await self._login()
        created = await self._create(auth)

        def signature_key() -> str:
            mock_post.reset_mock()
            self._notify()
            kwargs = mock_post.call_args.kwargs
            sent = kwargs["headers"]["X-Signature-256"]
            for key in (SIGNING_SECRET, "rotated-secret-value"):
                digest = hmac.new(key.encode(), kwargs["body"], hashlib.sha256)
                if sent == f"sha256={digest.hexdigest()}":
                    return key
            return "unknown"

        self.assertEqual(signature_key(), SIGNING_SECRET)

        # A patch that omits secrets keeps the stored one.
        await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", "name": "Renamed"}, headers=auth,
        )
        self.assertEqual(signature_key(), SIGNING_SECRET)

        await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}",
            json={"type": "webhook", "secrets": {"secret": "rotated-secret-value"}},
            headers=auth,
        )
        self.assertEqual(signature_key(), "rotated-secret-value")

    async def test_concurrent_changes_all_land(self) -> None:
        auth = await self._login()
        names = [f"hook-{i}" for i in range(8)]
        responses = await asyncio.gather(*(
            self.client.post(NOTIFIERS_PATH, json=create_body(name=name), headers=auth)
            for name in names
        ))
        self.assertEqual([r.status for r in responses], [201] * len(names))
        self.assertEqual(self._stored_count(), len(names))
        live = sorted(n.display_name for n in self.relays["ibkr"].notifiers)
        self.assertEqual(live, sorted(names))


class TestScopeByRelayId(ConsoleTestCase):
    """A notifier's scope lists relay ids. Two relays on one broker share nothing."""

    _SECOND = "3f9c2a7d"

    def make_relays(self) -> dict[str, BrokerRelay]:
        return {
            "ibkr": make_relay("ibkr"),
            self._SECOND: make_relay(self._SECOND, broker="ibkr", name="Second account"),
        }

    async def test_notifier_scoped_to_one_relay_does_not_reach_the_other_on_its_broker(
        self,
    ) -> None:
        auth = await self._login()
        created = await self._create(auth, relays=[self._SECOND])
        self.assertEqual(created["relays"], [self._SECOND])
        self.assertEqual(len(self.relays[self._SECOND].notifiers), 1)
        self.assertEqual(self.relays["ibkr"].notifiers, [])

        await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", "relays": ["ibkr"]}, headers=auth,
        )
        self.assertEqual(self.relays[self._SECOND].notifiers, [])
        self.assertEqual(len(self.relays["ibkr"].notifiers), 1)

    async def test_scope_naming_no_relay_of_this_instance_is_refused(self) -> None:
        auth = await self._login()
        # "kraken" is a broker, but no relay here has that id.
        for unknown in ("kraken", "Second account", "no-such-relay"):
            with self.subTest(unknown=unknown):
                resp = await self.client.post(
                    NOTIFIERS_PATH, json=create_body(relays=["ibkr", unknown]), headers=auth,
                )
                self.assertEqual(resp.status, 400)
                self.assertEqual(
                    await resp.json(),
                    {"error": "Invalid request", "fields": {"relays.1": "Unknown relay"}},
                )
        self.assertEqual(self._stored_count(), 0)

    async def test_update_cannot_add_an_unknown_relay(self) -> None:
        auth = await self._login()
        created = await self._create(auth, relays=["ibkr"])
        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{created['id']}", json={"type": "webhook", "relays": ["no-such-relay"]}, headers=auth,
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["fields"], {"relays.0": "Unknown relay"})
        # Nothing changed, in the console db or on the running relays.
        resp = await self.client.get(f"{NOTIFIERS_PATH}/{created['id']}", headers=auth)
        self.assertEqual((await resp.json())["relays"], ["ibkr"])
        self.assertEqual(len(self.relays["ibkr"].notifiers), 1)

    async def test_relay_that_no_longer_runs_can_stay_in_a_scope(self) -> None:
        """A relay taken out of RELAYS for a while must not block editing its notifiers."""
        auth = await self._login()
        created = await self._create(auth, relays=["ibkr"])
        with connect(self.db_path) as conn:
            conn.execute(
                "UPDATE notifiers SET relays = ? WHERE id = ?",
                (json.dumps(["ibkr", "not-running"]), created["id"]),
            )
            conn.commit()
        path = f"{NOTIFIERS_PATH}/{created['id']}"

        # Saving the form sends the whole scope back, the absent relay included.
        resp = await self.client.patch(
            path, json={"type": "webhook", "name": "Renamed", "relays": ["not-running", self._SECOND]}, headers=auth,
        )
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual((await resp.json())["relays"], ["not-running", self._SECOND])
        # It cannot be put back once it has been taken out of the scope.
        await self.client.patch(path, json={"type": "webhook", "relays": [self._SECOND]}, headers=auth)
        resp = await self.client.patch(path, json={"type": "webhook", "relays": ["not-running"]}, headers=auth)
        self.assertEqual(resp.status, 400)

    @patch(POST_TO_RECEIVER)
    async def test_test_delivery_is_sent_as_the_scoped_relay(self, mock_post: MagicMock) -> None:
        mock_post.return_value = receiver_answer()
        auth = await self._login()
        resp = await self.client.post(
            f"{NOTIFIERS_PATH}/test", json=create_body(relays=[self._SECOND]), headers=auth,
        )
        self.assertEqual(resp.status, 200)
        body = json.loads(mock_post.call_args.kwargs["body"])
        self.assertEqual((body["broker"], body["relayId"]), ("ibkr", self._SECOND))

    @patch(POST_TO_RECEIVER)
    async def test_saved_notifier_scoped_to_a_relay_that_no_longer_runs_can_be_tested(
        self, mock_post: MagicMock,
    ) -> None:
        mock_post.return_value = receiver_answer()
        auth = await self._login()
        created = await self._create(auth, relays=["ibkr"])
        with connect(self.db_path) as conn:
            conn.execute(
                "UPDATE notifiers SET relays = ? WHERE id = ?",
                (json.dumps(["not-running"]), created["id"]),
            )
            conn.commit()

        # A body may repeat an absent relay that is already in the stored scope.
        resp = await self.client.post(
            f"{NOTIFIERS_PATH}/{created['id']}/test",
            json={"type": "webhook", "relays": ["not-running"]}, headers=auth,
        )
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertTrue((await resp.json())["ok"])
        # No scoped relay runs, so the payload is sent as a running relay.
        body = json.loads(mock_post.call_args.kwargs["body"])
        self.assertEqual((body["broker"], body["relayId"]), ("ibkr", "ibkr"))

    @patch(POST_TO_RECEIVER)
    async def test_test_delivery_to_an_unknown_relay_is_refused_before_sending(
        self, mock_post: MagicMock,
    ) -> None:
        auth = await self._login()
        resp = await self.client.post(
            f"{NOTIFIERS_PATH}/test", json=create_body(relays=["no-such-relay"]), headers=auth,
        )
        self.assertEqual(resp.status, 400)
        created = await self._create(auth, relays=["ibkr"])
        resp = await self.client.post(
            f"{NOTIFIERS_PATH}/{created['id']}/test",
            json={"type": "webhook", "relays": ["no-such-relay"]}, headers=auth,
        )
        self.assertEqual(resp.status, 400)
        mock_post.assert_not_called()


class TestSendTestRoutes(ConsoleTestCase):
    @patch(POST_TO_RECEIVER)
    async def test_unsaved_values_are_tested_without_being_stored(
        self, mock_post: MagicMock,
    ) -> None:
        mock_post.return_value = receiver_answer()
        auth = await self._login()
        resp = await self.client.post(
            f"{NOTIFIERS_PATH}/test", json=create_body(relays=["kraken"]), headers=auth,
        )
        self.assertEqual(resp.status, 200)
        result = await resp.json()
        self.assertTrue(result["ok"])
        self.assertEqual(result["detail"], "Delivered")
        self.assertIsInstance(result["durationMs"], int)

        self.assertEqual(mock_post.call_args.args[0], WEBHOOK_URL)
        body = json.loads(mock_post.call_args.kwargs["body"])
        self.assertEqual(body["data"], [])
        self.assertEqual((body["broker"], body["relayId"]), ("kraken", "kraken"))
        # Nothing saved, nothing applied.
        self.assertEqual(self._stored_count(), 0)
        self.assertEqual(self.relays["kraken"].notifiers, [])

    async def test_webhook_test_has_threads_of_its_own_and_one_place_per_user(self) -> None:
        """Its receiver decides how long it lasts, so it takes no thread that others need."""
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)
        has_started = threading.Semaphore(0)
        thread_names: list[str] = []

        def answer_when_told(url: str, **request: object) -> ReceiverAnswer:
            thread_names.append(threading.current_thread().name)
            has_started.release()
            may_answer.wait(5)
            return receiver_answer()

        auth = await self._login()
        with patch(POST_TO_RECEIVER, new=answer_when_told):
            first = asyncio.get_running_loop().create_task(
                self.client.post(f"{NOTIFIERS_PATH}/test", json=create_body(), headers=auth),
            )
            self.assertTrue(await asyncio.to_thread(has_started.acquire, True, 5))
            second = await self.client.post(
                f"{NOTIFIERS_PATH}/test", json=create_body(), headers=auth,
            )
            self.assertEqual(second.status, 429)
            self.assertEqual(
                (await second.json())["error"], "Your previous test delivery is still going on",
            )
            may_answer.set()
            self.assertEqual((await first).status, 200)
            # The place is free again.
            third = await self.client.post(
                f"{NOTIFIERS_PATH}/test", json=create_body(), headers=auth,
            )
            self.assertEqual(third.status, 200)
        # The refused test sent nothing.
        self.assertEqual(len(thread_names), 2)
        for name in thread_names:
            self.assertTrue(name.startswith("webhook-test"), name)

    @patch(POST_TO_RECEIVER)
    async def test_failed_delivery_is_a_200_with_ok_false(self, mock_post: MagicMock) -> None:
        mock_post.return_value = receiver_answer(
            403, reason_phrase="Forbidden", headers={"Content-Type": "application/json"},
            body=b'{"error": "quota exceeded"}',
        )
        auth = await self._login()
        resp = await self.client.post(f"{NOTIFIERS_PATH}/test", json=create_body(), headers=auth)
        self.assertEqual(resp.status, 200)
        result = await resp.json()
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 403", result["detail"])
        self.assertIn("quota exceeded", result["detail"])

    @patch(POST_TO_RECEIVER)
    async def test_invalid_unsaved_values_are_rejected_before_sending(
        self, mock_post: MagicMock,
    ) -> None:
        auth = await self._login()
        resp = await self.client.post(
            f"{NOTIFIERS_PATH}/test", json=create_body(settings={"url": "nope"}), headers=auth,
        )
        self.assertEqual(resp.status, 400)
        mock_post.assert_not_called()

    @patch(POST_TO_RECEIVER)
    async def test_saved_notifier_is_tested_with_its_stored_secret(
        self, mock_post: MagicMock,
    ) -> None:
        mock_post.return_value = receiver_answer()
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.post(f"{NOTIFIERS_PATH}/{created['id']}/test", headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertTrue((await resp.json())["ok"])

        kwargs = mock_post.call_args.kwargs
        expected = hmac.new(SIGNING_SECRET.encode(), kwargs["body"], hashlib.sha256)
        self.assertEqual(kwargs["headers"]["X-Signature-256"], f"sha256={expected.hexdigest()}")

    @patch(POST_TO_RECEIVER)
    async def test_saved_notifier_can_be_tested_with_unsaved_edits(
        self, mock_post: MagicMock,
    ) -> None:
        """Editing the URL and testing must not require re-entering the secret."""
        mock_post.return_value = receiver_answer()
        auth = await self._login()
        created = await self._create(auth)
        resp = await self.client.post(
            f"{NOTIFIERS_PATH}/{created['id']}/test",
            json={"type": "webhook", "settings": {"url": "https://example.com/edited"}},
            headers=auth,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(mock_post.call_args.args[0], "https://example.com/edited")

        # The stored notifier and the live one still point at the saved URL.
        resp = await self.client.get(f"{NOTIFIERS_PATH}/{created['id']}", headers=auth)
        self.assertEqual((await resp.json())["settings"]["url"], WEBHOOK_URL)
        live = cast(WebhookNotifier, self.relays["ibkr"].notifiers[0])
        self.assertEqual(live._url, WEBHOOK_URL)

    async def test_testing_an_unknown_notifier_is_404(self) -> None:
        auth = await self._login()
        resp = await self.client.post(f"{NOTIFIERS_PATH}/nope/test", headers=auth)
        self.assertEqual(resp.status, 404)


class TestSendTestWithNoRelayRunning(ConsoleTestCase):
    relay_names = ()

    @patch(POST_TO_RECEIVER)
    async def test_payload_is_sent_as_the_env_relay_of_the_first_adapter(
        self, mock_post: MagicMock,
    ) -> None:
        """The payload contract requires a broker and a relay id."""
        mock_post.return_value = receiver_answer()
        auth = await self._login()
        resp = await self.client.post(f"{NOTIFIERS_PATH}/test", json=create_body(), headers=auth)
        self.assertEqual(resp.status, 200, await resp.text())
        body = json.loads(mock_post.call_args.kwargs["body"])
        self.assertEqual((body["broker"], body["relayId"]), ("ibkr", "ibkr"))


class TestDeliverySummaries(ConsoleTestCase):
    def _record_delivery(
        self, delivery_id: str, notifier_id: str, state: SentDeliveryState, *, age_s: int,
    ) -> int:
        now = int(time.time()) - age_s
        retrying = state == "retrying"
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            OwnedDeliveries(conn, self.admin_owner_id).record_send_outcome(
                DeliveryKey(relay_id=_IBKR, delivery_id=delivery_id, notifier_id=notifier_id),
                notifier_name="Prod hook", state=state, attempts=1,
                error=None if state == "delivered" else "HTTP 503", now=now,
                payload_json="{}" if retrying else None,
                next_attempt_at=now + 60 if retrying else None,
            )
        return now

    async def _summaries(self, auth: dict[str, str]) -> Any:
        resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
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
             self.assertLogs("console.notifiers.routes", level="ERROR"):
            resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertIsNone(body["deliverySummaries"])
        self.assertEqual(len(body["notifiers"]), 1)


class TestLiveReloadOfPausedNotifiers(ConsoleTestCase):
    async def test_pausing_moves_the_notifier_to_the_paused_list(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        self.assertEqual(self.relays["ibkr"].paused_notifiers, [])

        resp = await self.client.patch(
            f"{NOTIFIERS_PATH}/{notifier_id}", json={"type": "webhook", "enabled": False}, headers=auth,
        )
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(self.relays["ibkr"].notifiers, [])
        self.assertEqual(
            self.relays["ibkr"].paused_notifiers,
            [PausedNotifier(id=notifier_id, name="Prod hook")],
        )

        resp = await self.client.delete(f"{NOTIFIERS_PATH}/{notifier_id}", headers=auth)
        self.assertEqual(resp.status, 204)
        self.assertEqual(self.relays["ibkr"].paused_notifiers, [])


class TestDebugOverride(ConsoleTestCase):
    extra_env = {"DEBUG_WEBHOOK_PATH": "abc"}  # noqa: RUF012 — read-only class-level test config

    async def test_list_reports_the_override(self) -> None:
        auth = await self._login()
        await self._create(auth)
        resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        body = await resp.json()
        self.assertTrue(body["debugOverrideActive"])
        # The configured destination is still what the API shows...
        self.assertEqual(body["notifiers"][0]["settings"]["url"], WEBHOOK_URL)
        # ...while deliveries go to the debug inbox.
        live = cast(WebhookNotifier, self.relays["ibkr"].notifiers[0])
        self.assertEqual(live._url, "http://debug:9000/debug/webhook/abc")


if __name__ == "__main__":
    unittest.main()
