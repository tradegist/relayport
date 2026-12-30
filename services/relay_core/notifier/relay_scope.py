"""Which notifiers each relay sends to, and swapping them on the running relays.

A notifier applies to a relay when both have the same owner and the relay
is in the notifier's scope (none listed = every relay of that owner).
``applies_to_relay`` is the one place that decides it: the registry uses it
at startup, the API after every change (``apply_notifiers``, live reload)
and the delivery retry worker before each retry.
"""

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from relay_core.deliveries.recorder import PausedNotifier
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

from .base import BaseNotifier
from .queued_notifier import QueuedNotifier
from .records import NotifierRecord, build_notifier

if TYPE_CHECKING:
    from relay_core import BrokerRelay


def applies_to_relay(
    record: NotifierRecord, *, relay_id: RelayId, relay_owner_id: OwnerId | None,
) -> bool:
    """True when the notifier is the relay owner's and the relay is in its scope.

    Whether the notifier is enabled is not looked at. The owner is compared
    first and here, so that no caller can leave it out: a notifier never
    applies to another owner's relay, whatever its scope lists.
    """
    if record.owner_id != relay_owner_id:
        return False
    return record.relays is None or relay_id in record.relays


def notifiers_for_relay(
    records: Iterable[NotifierRecord],
    *,
    relay_id: RelayId,
    relay_owner_id: OwnerId | None,
) -> list[BaseNotifier]:
    """Build the notifiers one relay dispatches to: enabled and applying to it."""
    return [
        build_notifier(record)
        for record in records
        if record.enabled
        and applies_to_relay(record, relay_id=relay_id, relay_owner_id=relay_owner_id)
    ]


def paused_notifiers_for_relay(
    records: Iterable[NotifierRecord],
    *,
    relay_id: RelayId,
    relay_owner_id: OwnerId | None,
) -> list[PausedNotifier]:
    """List the notifiers that apply to a relay but are turned off.

    The deliveries db records them as skipped for each delivery. Each is
    built to know whether it uses the trade queue.
    """
    return [
        PausedNotifier(
            id=record.id, name=record.name,
            is_queued=isinstance(build_notifier(record), QueuedNotifier),
        )
        for record in records
        if not record.enabled
        and applies_to_relay(record, relay_id=relay_id, relay_owner_id=relay_owner_id)
    ]


def apply_notifiers(
    relays: Iterable["BrokerRelay"],
    *,
    owner_id: OwnerId,
    records: Sequence[NotifierRecord],
) -> None:
    """Swap the notifier lists of *owner_id*'s relays for ones built from *records*.

    *records* are that owner's stored notifiers. A relay of another owner
    is left exactly as it is.

    Every list is built before any is assigned, so a failure leaves all
    relays on their previous notifiers. Each relay gets a NEW list — the
    old one is never mutated, so a poll cycle or listener send that
    already took its reference finishes with the notifiers it started
    with, and the next one sees the new set. The same holds for
    ``relay.paused_notifiers``.

    Must be called from the event-loop thread.
    """
    targets = [relay for relay in relays if relay.owner_id == owner_id]
    built = [
        (
            notifiers_for_relay(records, relay_id=relay.id, relay_owner_id=relay.owner_id),
            paused_notifiers_for_relay(
                records, relay_id=relay.id, relay_owner_id=relay.owner_id,
            ),
        )
        for relay in targets
    ]
    for relay, (notifiers, paused) in zip(targets, built, strict=True):
        relay.notifiers = notifiers
        relay.paused_notifiers = paused
