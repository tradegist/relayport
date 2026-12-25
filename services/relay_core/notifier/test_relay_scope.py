"""Unit tests for notifier scope per relay and the live reload."""

import contextlib
import dataclasses
import os
import unittest
from collections.abc import Iterator
from typing import Any, cast
from unittest.mock import patch

from relay_core import BrokerRelay
from relay_core.deliveries.recorder import PausedNotifier
from relay_core.notifier.records import WebhookRecord, build_notifier
from relay_core.notifier.relay_scope import (
    apply_notifiers,
    notifiers_for_relay,
    paused_notifiers_for_relay,
)
from relay_core.notifier.webhook import WebhookNotifier
from relay_core.notifier.webhook_settings import WebhookSecrets, WebhookSettings
from relay_core.relay_id import RelayId
from shared import RelayName

_IBKR = RelayId("ibkr")
_KRAKEN = RelayId("kraken")

_NOW = "2026-01-01T00:00:00Z"

_LONG_SECRET = "0123456789abcdef-signing-key"

_URL = "https://example.com/hook"


def _record(**overrides: Any) -> WebhookRecord:
    base = WebhookRecord(
        id="n1",
        name="Prod hook",
        enabled=True,
        relays=None,
        settings=WebhookSettings(url=_URL),
        secrets=WebhookSecrets(secret=_LONG_SECRET),
        created_at=_NOW,
        updated_at=_NOW,
    )
    return dataclasses.replace(base, **overrides)


@contextlib.contextmanager
def _env(values: dict[str, str]) -> Iterator[None]:
    """Replace the whole environment, so no real notifier var leaks in."""
    with patch.dict(os.environ, values, clear=True):
        yield


def _webhook(notifier: object) -> WebhookNotifier:
    return cast(WebhookNotifier, notifier)


class TestNotifiersForRelay(unittest.TestCase):
    def test_all_relays_scope_applies_everywhere(self) -> None:
        with _env({}):
            self.assertEqual(len(notifiers_for_relay([_record()], _IBKR)), 1)
            self.assertEqual(len(notifiers_for_relay([_record()], _KRAKEN)), 1)

    def test_scoped_notifier_applies_only_to_its_relays(self) -> None:
        records = [_record(relays=["kraken"])]
        with _env({}):
            self.assertEqual(notifiers_for_relay(records, _IBKR), [])
            self.assertEqual(len(notifiers_for_relay(records, _KRAKEN)), 1)

    def test_disabled_notifier_is_skipped(self) -> None:
        with _env({}):
            self.assertEqual(notifiers_for_relay([_record(enabled=False)], _IBKR), [])

    def test_order_follows_the_records(self) -> None:
        records = [
            _record(id="a", settings=WebhookSettings(url="https://example.com/a")),
            _record(id="b", settings=WebhookSettings(url="https://example.com/b")),
        ]
        with _env({}):
            built = notifiers_for_relay(records, _IBKR)
        self.assertEqual([n.instance_label for n in built], ["a", "b"])


class TestPausedNotifiersForRelay(unittest.TestCase):
    def test_lists_only_disabled_notifiers_in_scope(self) -> None:
        records = [
            _record(id="on"),
            _record(id="off-all", name="Sheet", enabled=False),
            _record(id="off-kraken", enabled=False, relays=["kraken"]),
        ]
        self.assertEqual(
            paused_notifiers_for_relay(records, _IBKR),
            [PausedNotifier(id="off-all", name="Sheet")],
        )
        self.assertEqual(
            [p.id for p in paused_notifiers_for_relay(records, _KRAKEN)],
            ["off-all", "off-kraken"],
        )


def _relay(name: str) -> BrokerRelay:
    return BrokerRelay(
        id=RelayId(name), broker=cast(RelayName, name), name=name,
        notifiers=[])


class TestApplyNotifiers(unittest.TestCase):
    def test_each_relay_gets_its_scoped_notifiers(self) -> None:
        ibkr, kraken = _relay("ibkr"), _relay("kraken")
        records = [_record(id="all"), _record(id="k", relays=["kraken"])]
        with _env({}):
            apply_notifiers([ibkr, kraken], records)
        self.assertEqual([n.instance_label for n in ibkr.notifiers], ["all"])
        self.assertEqual([n.instance_label for n in kraken.notifiers], ["all", "k"])

    def test_previous_list_is_replaced_not_mutated(self) -> None:
        """A poll cycle holding the old list must finish with it unchanged."""
        relay = _relay("ibkr")
        in_flight = relay.notifiers
        with _env({}):
            apply_notifiers([relay], [_record()])
        self.assertEqual(in_flight, [])
        self.assertIsNot(relay.notifiers, in_flight)
        self.assertEqual(len(relay.notifiers), 1)

    def test_paused_notifiers_are_swapped_with_the_active_ones(self) -> None:
        relay = _relay("ibkr")
        in_flight = relay.paused_notifiers
        records = [_record(id="on"), _record(id="off", name="Sheet", enabled=False)]
        with _env({}):
            apply_notifiers([relay], records)
        self.assertEqual(relay.paused_notifiers, [PausedNotifier(id="off", name="Sheet")])
        self.assertEqual(in_flight, [])
        self.assertIsNot(relay.paused_notifiers, in_flight)
        with _env({}):
            apply_notifiers([relay], [_record(id="on")])
        self.assertEqual(relay.paused_notifiers, [])

    def test_removing_every_notifier_empties_the_relay(self) -> None:
        relay = _relay("ibkr")
        with _env({}):
            apply_notifiers([relay], [_record()])
            apply_notifiers([relay], [])
        self.assertEqual(relay.notifiers, [])

    def test_a_build_failure_leaves_every_relay_untouched(self) -> None:
        ibkr, kraken = _relay("ibkr"), _relay("kraken")
        with _env({}):
            apply_notifiers([ibkr, kraken], [_record(id="old")])
        before_ibkr, before_kraken = ibkr.notifiers, kraken.notifiers

        real_build = build_notifier
        calls = {"n": 0}

        def flaky(record: WebhookRecord) -> object:
            calls["n"] += 1
            if calls["n"] == 2:  # fails while building the second relay's list
                raise RuntimeError("boom")
            return real_build(record)

        with _env({}), patch("relay_core.notifier.relay_scope.build_notifier", side_effect=flaky), \
             self.assertRaises(RuntimeError):
            apply_notifiers([ibkr, kraken], [_record(id="new")])

        self.assertIs(ibkr.notifiers, before_ibkr)
        self.assertIs(kraken.notifiers, before_kraken)


if __name__ == "__main__":
    unittest.main()
