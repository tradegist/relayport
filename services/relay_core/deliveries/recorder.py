"""What ``notify()`` writes to the deliveries db while it dispatches.

Recording an outcome that is already final (delivered, failed, skipped) is
best-effort: a deliveries db that cannot be written must not stop a trade from
being delivered, so those errors are logged and the dispatch goes on.

Queuing a retry is the exception. A ``retrying`` row is the only place a
payload still owed to a notifier is kept once the fills are marked
processed, so ``queue_retry`` raises when the row cannot be committed —
the caller then must not mark the fills.

This module must not import ``relay_core.notifier`` at runtime: the
notifier package imports it.
"""

import contextlib
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from relay_core.encryption.stored_value import StoredValueError
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import SchemaVersionError

from .settings import get_delivery_retry_delays_s
from .store import DeliveryKey, OwnedDeliveries, connect, share_deliveries_connection

log = logging.getLogger("deliveries")


@dataclass(frozen=True, slots=True)
class PausedNotifier:
    """A notifier that applies to a relay but is turned off."""

    id: str
    name: str
    # True for a notifier that uses the trade queue: it is given no payload
    # without trades, so it is not recorded as having skipped one.
    is_queued: bool = False


class RetryNotQueuedError(Exception):
    """A delivery that must be retried could not be written to the deliveries db."""


class DeliveryRecorder:
    """Deliveries db access for one dispatch of one payload by one relay.

    Built by ``open_delivery_recorder``. Every row it reads or writes is
    the relay owner's. *conn* is None when the deliveries db could not be
    opened: reads then return nothing, final outcomes are not recorded, and
    ``queue_retry`` raises.
    """

    def __init__(
        self,
        conn: sqlite3.Connection | None,
        *,
        owner_id: OwnerId,
        relay_id: RelayId,
        delivery_id: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._deliveries = None if conn is None else OwnedDeliveries(conn, owner_id)
        self._relay_id = relay_id
        self._delivery_id = delivery_id
        self._clock = clock

    def _key(self, notifier_id: str) -> DeliveryKey:
        return DeliveryKey(
            relay_id=self._relay_id, delivery_id=self._delivery_id, notifier_id=notifier_id,
        )

    def find_delivered_or_queued_notifier_ids(self) -> set[str]:
        """Ids of the notifiers this delivery was delivered to or queued for.

        That is, the notifiers whose row is ``delivered`` or ``retrying``.
        Neither must be sent this delivery again: a ``delivered`` notifier
        already has the payload, and the delivery retry worker owns sending
        it to a ``retrying`` one. Returns an empty set when the deliveries db
        cannot be read: a duplicate beats a lost delivery.
        """
        if self._deliveries is None:
            return set()
        try:
            states = self._deliveries.get_delivery_states(self._relay_id, self._delivery_id)
        except sqlite3.Error:
            log.exception(
                "Delivery %s: cannot read the deliveries db — sending to "
                "every notifier", self._delivery_id,
            )
            return set()
        return {
            notifier_id for notifier_id, state in states.items()
            if state in ("delivered", "retrying")
        }

    def record_skipped(self, paused: PausedNotifier) -> None:
        """Record that a paused notifier was not sent this delivery."""
        if self._deliveries is None:
            return
        try:
            self._deliveries.record_skipped(
                self._key(paused.id), notifier_name=paused.name, now=int(self._clock()),
            )
        except sqlite3.Error:
            log.exception(
                "Delivery %s: cannot record the skipped notifier %s in the "
                "deliveries db", self._delivery_id, paused.id,
            )

    def record_delivered(
        self, notifier_id: str, notifier_name: str, *, attempts: int,
    ) -> None:
        if self._deliveries is None:
            return
        try:
            self._deliveries.record_send_outcome(
                self._key(notifier_id), notifier_name=notifier_name,
                state="delivered", attempts=attempts, error=None,
                now=int(self._clock()),
            )
        except sqlite3.Error:
            log.exception(
                "Delivery %s: delivered to notifier %s but the deliveries db "
                "could not record it", self._delivery_id, notifier_id,
            )

    def record_failed(
        self,
        notifier_id: str,
        notifier_name: str,
        *,
        attempts: int,
        error: str,
        is_resent_by_engine: bool,
    ) -> None:
        """Record a failure for which no retry is queued.

        ``is_resent_by_engine`` is True when every notifier failed: the caller
        leaves the fills unmarked, so the engine sends them again. False
        means the relay gave up on this notifier for this delivery.
        """
        if self._deliveries is None:
            return
        try:
            self._deliveries.record_send_outcome(
                self._key(notifier_id), notifier_name=notifier_name,
                state="failed", attempts=attempts, error=error,
                now=int(self._clock()), is_resent_by_engine=is_resent_by_engine,
            )
        except sqlite3.Error:
            log.exception(
                "Delivery %s: cannot record the failure of notifier %s in the "
                "deliveries db", self._delivery_id, notifier_id,
            )

    def queue_retry(
        self,
        notifier_id: str,
        notifier_name: str,
        *,
        attempts: int,
        error: str,
        payload_json: str,
        has_debug_override: bool,
    ) -> bool:
        """Hand a failed delivery over to the delivery retry worker.

        ``has_debug_override`` is True when ``DEBUG_WEBHOOK_PATH`` sent this
        dispatch to the debug inbox; the retry worker then never sends the
        payload to the notifier's own destination.

        Returns False when retries are turned off
        (``DELIVERY_RETRY_DELAYS_S=none``): the failure is then recorded as
        final and nothing is queued.

        Raises:
            RetryNotQueuedError: When the row cannot be committed. The
                delivery is then owed by nobody, so the caller must leave
                the fills unmarked.
        """
        delays_s = get_delivery_retry_delays_s()
        if not delays_s:
            self.record_failed(
                notifier_id, notifier_name, attempts=attempts, error=error,
                is_resent_by_engine=False,
            )
            return False
        if self._deliveries is None:
            raise RetryNotQueuedError(
                f"Delivery {self._delivery_id}: the deliveries db is "
                f"unavailable, so the retry for notifier {notifier_id} cannot "
                "be queued"
            )
        now = int(self._clock())
        try:
            self._deliveries.record_send_outcome(
                self._key(notifier_id), notifier_name=notifier_name,
                state="retrying", attempts=attempts, error=error, now=now,
                payload_json=payload_json, next_attempt_at=now + delays_s[0],
                has_debug_override=has_debug_override,
            )
        except (sqlite3.Error, StoredValueError) as exc:
            raise RetryNotQueuedError(
                f"Delivery {self._delivery_id}: cannot queue the retry for "
                f"notifier {notifier_id} in the deliveries db "
                f"({type(exc).__name__})"
            ) from exc
        return True


@contextlib.contextmanager
def open_delivery_recorder(
    *, owner_id: OwnerId, relay_id: RelayId, delivery_id: str,
) -> Iterator[DeliveryRecorder]:
    """Open the deliveries db for one dispatch, in the calling thread.

    *owner_id* is the owner of the relay that dispatches. Never raises on
    a deliveries db that cannot be opened — see ``DeliveryRecorder``.

    The rest of the dispatch in this thread uses the same connection: the
    trade queue and the numbers of a code run. Each of their writes, and of
    the recorder's, is a ``write_transaction``, so one that fails leaves
    nothing open for the next to commit.
    """
    with share_deliveries_connection(), contextlib.ExitStack() as opened:
        conn: sqlite3.Connection | None
        try:
            conn = opened.enter_context(connect())
        except (sqlite3.Error, OSError, SchemaVersionError):
            log.exception(
                "Delivery %s: cannot open the deliveries db — this delivery "
                "will not be recorded", delivery_id,
            )
            conn = None
        yield DeliveryRecorder(
            conn, owner_id=owner_id, relay_id=relay_id, delivery_id=delivery_id,
        )
