"""Which notifiers each relay sends to, and swapping them on the running relays.

A notifier's scope is the relays it applies to (none listed = every relay).
The registry uses this at startup; the API uses ``apply_notifiers`` after
every change (live reload).
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING

from relay_core.deliveries.recorder import PausedNotifier
from relay_core.relay_id import RelayId

from .base import BaseNotifier
from .records import NotifierRecord, build_notifier

if TYPE_CHECKING:
    from relay_core import BrokerRelay


def applies_to_relay(record: NotifierRecord, relay_id: RelayId) -> bool:
    """True when *relay_id* is in the notifier's scope (enabled or not)."""
    return record.relays is None or relay_id in record.relays


def notifiers_for_relay(
    records: Iterable[NotifierRecord], relay_id: RelayId,
) -> list[BaseNotifier]:
    """Build the notifiers one relay dispatches to: enabled and in scope."""
    return [
        build_notifier(record)
        for record in records
        if record.enabled and applies_to_relay(record, relay_id)
    ]


def paused_notifiers_for_relay(
    records: Iterable[NotifierRecord], relay_id: RelayId,
) -> list[PausedNotifier]:
    """List the notifiers in a relay's scope that are turned off.

    The deliveries db records them as skipped for each delivery.
    """
    return [
        PausedNotifier(id=record.id, name=record.name)
        for record in records
        if not record.enabled and applies_to_relay(record, relay_id)
    ]


def apply_notifiers(
    relays: Iterable["BrokerRelay"], records: list[NotifierRecord],
) -> None:
    """Swap every relay's notifier list for one built from *records*.

    Every list is built before any is assigned, so a failure leaves all
    relays on their previous notifiers. Each relay gets a NEW list — the
    old one is never mutated, so a poll cycle or listener send that
    already took its reference finishes with the notifiers it started
    with, and the next one sees the new set. The same holds for
    ``relay.paused_notifiers``.

    Must be called from the event-loop thread.
    """
    targets = list(relays)
    built = [
        (
            notifiers_for_relay(records, relay.id),
            paused_notifiers_for_relay(records, relay.id),
        )
        for relay in targets
    ]
    for relay, (notifiers, paused) in zip(targets, built, strict=True):
        relay.notifiers = notifiers
        relay.paused_notifiers = paused
