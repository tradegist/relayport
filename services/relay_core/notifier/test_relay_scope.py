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
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.google_sheet.test_support import make_record as make_sheet_record
from relay_core.notifier.records import NotifierRecord, build_notifier
from relay_core.notifier.relay_scope import (
    applies_to_relay,
    apply_notifiers,
    notifiers_for_relay,
    paused_notifiers_for_relay,
)
from relay_core.notifier.webhook.notifier import WebhookNotifier
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.notifier.webhook.settings import WebhookSecrets, WebhookSettings
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import RelayName

_IBKR = RelayId("ibkr")
_KRAKEN = RelayId("kraken")

_OWNER = OwnerId("a" * 32)
_OTHER_OWNER = OwnerId("b" * 32)

_NOW = "2026-01-01T00:00:00Z"

_LONG_SECRET = "0123456789abcdef-signing-key"

_URL = "https://example.com/hook"


def _record(**overrides: Any) -> WebhookRecord:
    base = WebhookRecord(
        id="n1",
        owner_id=_OWNER,
        name="Prod hook",
        enabled=True,
        relays=None,
        settings=WebhookSettings(url=_URL),
        secrets=WebhookSecrets(secret=_LONG_SECRET),
        created_at=_NOW,
        updated_at=_NOW,
        turned_on_at=None, relayport_pause=None,
    )
    return dataclasses.replace(base, **overrides)


@contextlib.contextmanager
def _env(values: dict[str, str]) -> Iterator[None]:
    """Replace the whole environment, so no real notifier var leaks in."""
    with patch.dict(os.environ, values, clear=True):
        yield


def _webhook(notifier: object) -> WebhookNotifier:
    return cast(WebhookNotifier, notifier)


def _notifier_ids(
    records: list[WebhookRecord], relay_id: RelayId, relay_owner_id: OwnerId | None = _OWNER,
) -> list[str]:
    """Ids of the notifiers a relay of *relay_owner_id* dispatches to."""
    built = notifiers_for_relay(records, relay_id=relay_id, relay_owner_id=relay_owner_id)
    return [notifier.instance_label for notifier in built]


def _paused_ids(
    records: list[WebhookRecord], relay_id: RelayId, relay_owner_id: OwnerId | None = _OWNER,
) -> list[str]:
    paused = paused_notifiers_for_relay(
        records, relay_id=relay_id, relay_owner_id=relay_owner_id,
    )
    return [notifier.id for notifier in paused]


class TestNotifiersForRelay(unittest.TestCase):
    def test_all_relays_scope_applies_everywhere(self) -> None:
        with _env({}):
            self.assertEqual(_notifier_ids([_record()], _IBKR), ["n1"])
            self.assertEqual(_notifier_ids([_record()], _KRAKEN), ["n1"])

    def test_scoped_notifier_applies_only_to_its_relays(self) -> None:
        records = [_record(relays=["kraken"])]
        with _env({}):
            self.assertEqual(_notifier_ids(records, _IBKR), [])
            self.assertEqual(_notifier_ids(records, _KRAKEN), ["n1"])

    def test_disabled_notifier_is_skipped(self) -> None:
        with _env({}):
            self.assertEqual(_notifier_ids([_record(enabled=False)], _IBKR), [])

    def test_order_follows_the_records(self) -> None:
        records = [
            _record(id="a", settings=WebhookSettings(url="https://example.com/a")),
            _record(id="b", settings=WebhookSettings(url="https://example.com/b")),
        ]
        with _env({}):
            self.assertEqual(_notifier_ids(records, _IBKR), ["a", "b"])

    def test_built_notifier_carries_its_owner(self) -> None:
        """``notify()`` compares it with the relay's owner before sending."""
        with _env({}):
            [built] = notifiers_for_relay([_record()], relay_id=_IBKR, relay_owner_id=_OWNER)
        self.assertEqual(built.owner_id, _OWNER)


class TestNotifiersOfAnotherOwner(unittest.TestCase):
    """A notifier never applies to another owner's relay, whatever its scope lists."""

    def test_notifier_for_all_relays_means_all_of_its_owners_relays(self) -> None:
        record = _record(relays=None)
        self.assertTrue(applies_to_relay(record, relay_id=_IBKR, relay_owner_id=_OWNER))
        self.assertFalse(applies_to_relay(record, relay_id=_IBKR, relay_owner_id=_OTHER_OWNER))

    def test_scope_that_names_another_owners_relay_does_not_apply_to_it(self) -> None:
        record = _record(relays=[_IBKR])
        self.assertFalse(applies_to_relay(record, relay_id=_IBKR, relay_owner_id=_OTHER_OWNER))

    def test_a_relay_nobody_owns_gets_no_stored_notifier(self) -> None:
        """A stored notifier has an owner; a relay with the web console off has none."""
        self.assertFalse(applies_to_relay(_record(), relay_id=_IBKR, relay_owner_id=None))

    def test_relay_gets_only_the_notifiers_of_its_owner(self) -> None:
        records = [
            _record(id="mine"),
            _record(id="theirs", owner_id=_OTHER_OWNER),
            _record(id="theirs-scoped", owner_id=_OTHER_OWNER, relays=[_IBKR]),
        ]
        with _env({}):
            self.assertEqual(_notifier_ids(records, _IBKR, _OWNER), ["mine"])
            self.assertEqual(
                _notifier_ids(records, _IBKR, _OTHER_OWNER), ["theirs", "theirs-scoped"],
            )

    def test_paused_notifier_of_another_owner_is_not_listed(self) -> None:
        """Its name would otherwise be written to the relay owner's delivery rows."""
        records = [
            _record(id="mine-off", enabled=False),
            _record(id="theirs-off", owner_id=_OTHER_OWNER, enabled=False),
        ]
        self.assertEqual(_paused_ids(records, _IBKR, _OWNER), ["mine-off"])


class TestPausedNotifiersForRelay(unittest.TestCase):
    def test_lists_only_disabled_notifiers_in_scope(self) -> None:
        records = [
            _record(id="on"),
            _record(id="off-all", name="Sheet", enabled=False),
            _record(id="off-kraken", enabled=False, relays=["kraken"]),
        ]
        self.assertEqual(
            paused_notifiers_for_relay(records, relay_id=_IBKR, relay_owner_id=_OWNER),
            [PausedNotifier(id="off-all", name="Sheet")],
        )
        self.assertEqual(_paused_ids(records, _KRAKEN), ["off-all", "off-kraken"])

    def test_says_which_ones_use_the_trade_queue_and_builds_none(self) -> None:
        """It runs at every start and every live reload, for each relay."""
        records: list[NotifierRecord] = [
            _record(id="off-webhook", enabled=False),
            make_sheet_record("off-queued", owner_id=_OWNER, enabled=False),
            # Also one that keeps trades for 0 days: the queue records its deliveries.
            make_sheet_record(
                "off-queued-0-days", owner_id=_OWNER, enabled=False, keep_unsent_days=0,
            ),
        ]
        with _env({}), patch.object(BaseNotifier, "__init__", return_value=None) as build:
            paused = paused_notifiers_for_relay(
                records, relay_id=_IBKR, relay_owner_id=_OWNER,
            )
        self.assertEqual(
            {notifier.id: notifier.is_queued for notifier in paused},
            {"off-webhook": False, "off-queued": True, "off-queued-0-days": True},
        )
        build.assert_not_called()


def _relay(name: str, owner_id: OwnerId = _OWNER) -> BrokerRelay:
    return BrokerRelay(
        id=RelayId(name), broker=cast(RelayName, name), name=name,
        notifiers=[], owner_id=owner_id)


class TestApplyNotifiers(unittest.TestCase):
    def test_each_relay_gets_its_scoped_notifiers(self) -> None:
        ibkr, kraken = _relay("ibkr"), _relay("kraken")
        records = [_record(id="all"), _record(id="k", relays=["kraken"])]
        with _env({}):
            apply_notifiers([ibkr, kraken], owner_id=_OWNER, records=records)
        self.assertEqual([n.instance_label for n in ibkr.notifiers], ["all"])
        self.assertEqual([n.instance_label for n in kraken.notifiers], ["all", "k"])

    def test_previous_list_is_replaced_not_mutated(self) -> None:
        """A poll cycle holding the old list must finish with it unchanged."""
        relay = _relay("ibkr")
        in_flight = relay.notifiers
        with _env({}):
            apply_notifiers([relay], owner_id=_OWNER, records=[_record()])
        self.assertEqual(in_flight, [])
        self.assertIsNot(relay.notifiers, in_flight)
        self.assertEqual(len(relay.notifiers), 1)

    def test_paused_notifiers_are_swapped_with_the_active_ones(self) -> None:
        relay = _relay("ibkr")
        in_flight = relay.paused_notifiers
        records = [_record(id="on"), _record(id="off", name="Sheet", enabled=False)]
        with _env({}):
            apply_notifiers([relay], owner_id=_OWNER, records=records)
        self.assertEqual(relay.paused_notifiers, [PausedNotifier(id="off", name="Sheet")])
        self.assertEqual(in_flight, [])
        self.assertIsNot(relay.paused_notifiers, in_flight)
        with _env({}):
            apply_notifiers([relay], owner_id=_OWNER, records=[_record(id="on")])
        self.assertEqual(relay.paused_notifiers, [])

    def test_removing_every_notifier_empties_the_relay(self) -> None:
        relay = _relay("ibkr")
        with _env({}):
            apply_notifiers([relay], owner_id=_OWNER, records=[_record()])
            apply_notifiers([relay], owner_id=_OWNER, records=[])
        self.assertEqual(relay.notifiers, [])

    def test_a_build_failure_leaves_every_relay_untouched(self) -> None:
        ibkr, kraken = _relay("ibkr"), _relay("kraken")
        with _env({}):
            apply_notifiers([ibkr, kraken], owner_id=_OWNER, records=[_record(id="old")])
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
            apply_notifiers([ibkr, kraken], owner_id=_OWNER, records=[_record(id="new")])

        self.assertIs(ibkr.notifiers, before_ibkr)
        self.assertIs(kraken.notifiers, before_kraken)


class TestApplyNotifiersOfOneOwner(unittest.TestCase):
    """A change made by one owner is applied to that owner's relays only."""

    def test_relays_of_another_owner_keep_their_lists(self) -> None:
        mine, theirs = _relay("ibkr"), _relay("kraken", owner_id=_OTHER_OWNER)
        with _env({}):
            apply_notifiers(
                [theirs], owner_id=_OTHER_OWNER, records=[_record(id="t", owner_id=_OTHER_OWNER)],
            )
        their_notifiers, their_paused = theirs.notifiers, theirs.paused_notifiers

        with _env({}):
            apply_notifiers([mine, theirs], owner_id=_OWNER, records=[_record(id="m")])

        self.assertEqual([n.instance_label for n in mine.notifiers], ["m"])
        # The same list objects: not rebuilt, not emptied.
        self.assertIs(theirs.notifiers, their_notifiers)
        self.assertIs(theirs.paused_notifiers, their_paused)
        self.assertEqual([n.instance_label for n in theirs.notifiers], ["t"])

    def test_record_of_another_owner_reaches_no_relay(self) -> None:
        """Even when it is handed in with the owner's own records."""
        mine, theirs = _relay("ibkr"), _relay("kraken", owner_id=_OTHER_OWNER)
        records = [_record(id="m"), _record(id="t", owner_id=_OTHER_OWNER, relays=None)]
        with _env({}):
            apply_notifiers([mine, theirs], owner_id=_OWNER, records=records)
        self.assertEqual([n.instance_label for n in mine.notifiers], ["m"])
        self.assertEqual(theirs.notifiers, [])


if __name__ == "__main__":
    unittest.main()
