"""Delivery retry worker.

Re-sends the ``retrying`` rows: payloads that reached some of a relay's
notifiers but not this one. The fills behind them are already marked
processed, so the engines will not send them again — this worker is the
only thing that still can.

Each attempt uses the notifier's *current* stored configuration, so an
operator who corrects a URL or a secret fixes the pending retries too. One
exception: a retry queued while ``DEBUG_WEBHOOK_PATH`` sent every webhook
to the debug inbox is dropped, never sent, once the relay runs without it.

The worker finds the due rows of every owner (``all_owners.py``). Each row
is then handled for its own owner only: its notifier is looked up among
that owner's notifiers, and its outcome is written through that owner's
``OwnedDeliveries``.
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable

from pydantic import ValidationError

from relay_core.alerter import send_alert
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.encryption.stored_value import DamagedValueError
from relay_core.notifier import can_retry_later, short_failure_reason
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.debug_inbox import debug_webhook_url
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.records import NotifierRecord, build_notifier, record_from_row
from relay_core.notifier.relay_scope import applies_to_relay

from .all_owners import (
    DueRetry,
    UnreadableRetry,
    list_due_retries_of_all_owners,
    prune_deliveries_of_all_owners,
)
from .settings import get_delivery_retention_days, get_delivery_retry_delays_s
from .store import DeliveryKey, OwnedDeliveries, connect
from .trade_queue.all_owners import prune_trade_queue_of_all_owners
from .trade_queue.limits import CODE_RUN_RETENTION_DAYS

log = logging.getLogger("deliveries.retries")

# Seconds between two looks at the deliveries db for due retries.
RETRY_CHECK_INTERVAL_S = 30
PRUNE_INTERVAL_S = 24 * 3600

_UNREADABLE_PAYLOAD = "Stored payload cannot be read"


def _find_notifier_record(
    console_conn: sqlite3.Connection, retry: DueRetry,
) -> NotifierRecord | None:
    """Return the notifier a retry is owed to, as stored now.

    Looked up among the notifiers of the row's owner: None when it was
    deleted, and for an id that is another owner's notifier.
    """
    row = OwnedNotifiers(console_conn, retry.owner_id).get_notifier(retry.key.notifier_id)
    return None if row is None else record_from_row(row)


def _alert_abandoned_delivery(
    retry: DueRetry, notifier: BaseNotifier, *, reason: str, retries_made: int,
) -> None:
    """Email the operator that a delivery will not be retried again.

    Explicit fields only — never the payload, which holds account data.
    """
    send_alert(
        subject=(
            f"[relayport] {retry.notifier_name} ({retry.key.relay_id}): "
            f"delivery failed, no more retries — {reason}"
        ),
        body=(
            f"Notifier:    {retry.notifier_name}\n"
            f"Notifier id: {retry.key.notifier_id}\n"
            f"Relay:       {retry.key.relay_id}\n"
            f"Destination: {notifier.destination}\n"
            f"Delivery id: {retry.key.delivery_id}\n"
            f"Retries:     {retries_made}\n"
            f"Failure:     {reason}\n"
            "\n"
            "This notifier did not receive the delivery, and RelayPort has "
            "stopped retrying it. The trades are marked as processed, so they "
            "will not be sent to it again.\n"
            "\n"
            "Trade payload is intentionally omitted (may contain account data).\n"
        ),
        # One key per notifier: a run of abandoned deliveries produces one
        # email per cooldown window, and each one is still logged.
        key=f"delivery-abandoned:{retry.key.notifier_id}",
    )


def _end_unreadable_retry(
    deliveries: OwnedDeliveries, key: DeliveryKey, notifier_name: str, *, now: int,
) -> None:
    """End a retry whose payload is damaged, and email the operator."""
    log.error(
        "Delivery %s: the stored payload owed to notifier %s cannot be read — giving "
        "up; the trades are marked processed and will not be sent to it again",
        key.delivery_id, key.notifier_id,
    )
    deliveries.record_retry_outcome(
        key, state="failed", was_sent=False, error=_UNREADABLE_PAYLOAD, now=now,
    )
    send_alert(
        subject=(
            f"[relayport] {notifier_name} ({key.relay_id}): "
            "delivery failed, no more retries — stored payload cannot be read"
        ),
        body=(
            f"Notifier:    {notifier_name}\n"
            f"Notifier id: {key.notifier_id}\n"
            f"Relay:       {key.relay_id}\n"
            f"Delivery id: {key.delivery_id}\n"
            f"Failure:     {_UNREADABLE_PAYLOAD}\n"
            "\n"
            "The payload kept for this retry was changed or damaged in the "
            "deliveries db, so it cannot be decrypted. This notifier did not "
            "receive the delivery, and the trades will not be sent to it again.\n"
        ),
        key=f"delivery-abandoned:{key.notifier_id}",
    )


def end_unreadable_retries(
    conn: sqlite3.Connection, unreadable: list[UnreadableRetry], *, now: int,
) -> None:
    """End the retries that the start found unreadable, each for its own owner."""
    for retry in unreadable:
        try:
            _end_unreadable_retry(
                OwnedDeliveries(conn, retry.owner_id), retry.key, retry.notifier_name, now=now,
            )
        except sqlite3.Error:
            raise
        except Exception:
            # The row is ended already: an email that fails must not stop the start.
            log.exception(
                "Delivery %s: cannot send the alert about its unreadable payload",
                retry.key.delivery_id,
            )


def _retry_delivery(
    deliveries: OwnedDeliveries,
    retry: DueRetry,
    record: NotifierRecord | None,
    delays_s: tuple[int, ...],
    clock: Callable[[], float],
) -> None:
    """Send one due delivery again and record what happened.

    *deliveries* and *record* are those of the row's owner. Logs name a
    notifier by its store id: its name is free text the operator typed,
    which may hold a domain or an address.
    """
    delivery_id = retry.key.delivery_id

    if retry.has_debug_override and not debug_webhook_url():
        # The payload was meant for the debug inbox and may hold a made-up
        # fill (make fake-fill): the notifier's own destination must never
        # receive it.
        log.warning(
            "Delivery %s: the retry to notifier %s was queued for the debug "
            "inbox and DEBUG_WEBHOOK_PATH is now unset — dropped, not sent to "
            "the notifier's own destination",
            delivery_id, retry.key.notifier_id,
        )
        deliveries.record_retry_outcome(
            retry.key, state="failed", was_sent=False,
            error="Queued for the debug inbox; DEBUG_WEBHOOK_PATH is now unset",
            now=int(clock()),
        )
        return

    if record is None:
        log.warning(
            "Delivery %s: notifier %s was deleted — its retry is dropped",
            delivery_id, retry.key.notifier_id,
        )
        deliveries.record_retry_outcome(
            retry.key, state="failed", was_sent=False,
            error="Notifier was deleted", now=int(clock()),
        )
        return

    if not record.enabled or not applies_to_relay(
        record, relay_id=retry.key.relay_id, relay_owner_id=retry.owner_id,
    ):
        # Skipped, not queued: a retry that comes due while its notifier
        # is paused (or out of the relay's scope) is dropped. Turning the
        # notifier back on before then lets the retry go ahead.
        log.warning(
            "Delivery %s: notifier %s is paused or no longer applies to "
            "relay %s — its retry is dropped",
            delivery_id, record.id, retry.key.relay_id,
        )
        deliveries.record_retry_outcome(
            retry.key, state="skipped", was_sent=False,
            error=None, now=int(clock()),
        )
        return

    try:
        payload_json = deliveries.get_retry_payload(retry.key)
    except DamagedValueError:
        _end_unreadable_retry(
            deliveries, retry.key, retry.notifier_name, now=int(clock()),
        )
        return
    if payload_json is None:
        # An engine dispatch settled the row since it was listed.
        return

    notifier = build_notifier(record)
    retries_made = retry.retry_count + 1
    try:
        # A validation error's text echoes the stored payload (account
        # data), so it is neither logged nor chained.
        try:
            payload = WebhookPayloadTrades.model_validate_json(payload_json)
        except ValidationError:
            raise RuntimeError("Stored payload is not a valid trades payload") from None
        notifier.send(payload)
    except Exception as exc:
        # Reason only: an error's message can name the destination and hold what
        # the receiver answered.
        reason = short_failure_reason(exc)
        if can_retry_later(exc) and retries_made < len(delays_s):
            delay_s = delays_s[retries_made]
            log.warning(
                "Delivery %s: retry %d/%d to notifier %s failed (%s) — next "
                "retry in %ds",
                delivery_id, retries_made, len(delays_s), record.id, reason, delay_s,
            )
            now = int(clock())
            deliveries.record_retry_outcome(
                retry.key, state="retrying", was_sent=True,
                error=reason, now=now, next_attempt_at=now + delay_s,
            )
            return
        log.error(
            "Delivery %s: notifier %s still failing after %d retry attempt(s) (%s) — "
            "giving up; the trades are marked processed and will not be sent "
            "to it again",
            delivery_id, record.id, retries_made, reason,
        )
        deliveries.record_retry_outcome(
            retry.key, state="failed", was_sent=True,
            error=reason, now=int(clock()),
        )
        _alert_abandoned_delivery(
            retry, notifier, reason=reason, retries_made=retries_made,
        )
        return

    log.info(
        "Delivery %s: delivered to notifier %s on retry %d",
        delivery_id, record.id, retries_made,
    )
    deliveries.record_retry_outcome(
        retry.key, state="delivered", was_sent=True,
        error=None, now=int(clock()),
    )


def retry_due_deliveries(clock: Callable[[], float] = time.time) -> int:
    """Send every due ``retrying`` delivery once. Returns how many were handled.

    Blocking (SQLite and HTTP, up to the notifier's timeout per delivery)
    — call from a worker thread. Opens its own connections. One failing
    delivery does not stop the others.
    """
    with connect() as conn:
        due = list_due_retries_of_all_owners(conn, int(clock()))
        if not due:
            return 0
        delays_s = get_delivery_retry_delays_s()
        with connect_console_db() as console_conn:
            for retry in due:
                try:
                    _retry_delivery(
                        OwnedDeliveries(conn, retry.owner_id),
                        retry,
                        _find_notifier_record(console_conn, retry),
                        delays_s,
                        clock,
                    )
                except Exception:
                    # The row stays due and is tried again on the next check.
                    log.exception(
                        "Delivery %s: unexpected error while retrying it",
                        retry.key.delivery_id,
                    )
    return len(due)


def prune_old_deliveries(clock: Callable[[], float] = time.time) -> int:
    """Delete deliveries db rows past ``DELIVERY_RETENTION_DAYS``. Blocking.

    The trade queue's memory of the trades it saw and the last error of a
    notifier's code are kept as long, and the numbers of the runs of users'
    code for ``CODE_RUN_RETENTION_DAYS``.
    """
    days = get_delivery_retention_days()
    with connect() as conn:
        deleted = prune_deliveries_of_all_owners(conn, days=days, now=int(clock()))
        prune_trade_queue_of_all_owners(
            conn, seen_trade_days=days, code_run_days=CODE_RUN_RETENTION_DAYS,
            code_error_days=days, now=int(clock()),
        )
    if deleted:
        log.info("Deliveries db: pruned %d row(s) older than %d days", deleted, days)
    return deleted


def validate_delivery_settings() -> None:
    """Read the delivery env vars so a bad value stops the relay at boot.

    Raises:
        SystemExit: When DELIVERY_RETENTION_DAYS or DELIVERY_RETRY_DELAYS_S
            is invalid.
    """
    get_delivery_retention_days()
    get_delivery_retry_delays_s()


async def run_delivery_retries() -> None:
    """Retry due deliveries forever, and prune the deliveries db once a day.

    One iteration runs at a time, so two workers never send the same row.
    """
    last_prune_at: float | None = None
    while True:
        now = time.monotonic()
        if last_prune_at is None or now - last_prune_at >= PRUNE_INTERVAL_S:
            # Counted as done even when it fails: a deliveries db that cannot be
            # pruned must not be hammered every cycle, nor block the retries.
            last_prune_at = now
            try:
                await asyncio.to_thread(prune_old_deliveries)
            except Exception:
                log.exception("Deliveries db prune failed — next try in a day")
        try:
            await asyncio.to_thread(retry_due_deliveries)
        except Exception:
            log.exception("Delivery retry cycle failed — will try again")
        await asyncio.sleep(RETRY_CHECK_INTERVAL_S)
