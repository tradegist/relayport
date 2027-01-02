"""Test delivery — one marked payload sent to a notifier on request."""

import logging
import math
import sqlite3
import time
from collections.abc import Callable

from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.limits import MAX_ROWS_PER_HOUR
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.notifier.base import NotifierSendError
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.queued_notifier import QueuedNotifier, QueuedSendError
from relay_core.notifier.records import NotifierRecord, build_notifier, now_iso
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import RelayName

from ..api import ApiError
from ..call_queue import CallQueue, CallQueueFullError, OwnerCallLimitError
from ..models import NotifierTestResult

log = logging.getLogger("console.notifiers.delivery_tester")

# A test of a webhook lasts as long as its receiver takes, up to the limit of
# an exchange. It therefore has threads of its own, and one user one place.
MAX_CONCURRENT_WEBHOOK_TESTS = 4
MAX_WAITING_WEBHOOK_TESTS = 8
MAX_WEBHOOK_TESTS_PER_OWNER = 1
_NO_PLACE_RETRY_AFTER_S = 10


def build_webhook_test_queue() -> CallQueue:
    return CallQueue(
        max_concurrent=MAX_CONCURRENT_WEBHOOK_TESTS, max_waiting=MAX_WAITING_WEBHOOK_TESTS,
        max_per_owner=MAX_WEBHOOK_TESTS_PER_OWNER, thread_name_prefix="webhook-test",
    )


async def run_webhook_test(
    webhook_tests: CallQueue,
    record: NotifierRecord,
    broker: RelayName,
    relay_id: RelayId,
) -> NotifierTestResult:
    """Send a test with the webhook *record*, in the threads of these tests.

    Never in the threads that the engines and the rest of the console share:
    whoever runs the receiver decides how long the answer takes.

    Raises:
        ApiError: 429, when there is no place. Nothing was sent.
    """
    try:
        running = webhook_tests.start(record.owner_id, send_test, record, broker, relay_id)
    except OwnerCallLimitError:
        raise ApiError(429, "Your previous test delivery is still going on") from None
    except CallQueueFullError:
        log.warning("Test delivery refused: too many in progress")
        raise ApiError(
            429, "Too many test deliveries at the moment. Try again in a few seconds",
            headers={"Retry-After": str(_NO_PLACE_RETRY_AFTER_S)},
        ) from None
    return await running


def _hourly_limit_reached(wait_s: int) -> QueuedSendError:
    minutes = max(math.ceil(wait_s / 60), 1)
    return QueuedSendError(
        "The limit on rows is reached", reason="A limit on writes was reached",
        outcome="not_sent", cause="destination", reached_limit="rows_per_hour",
        owner_detail=(
            f"Not added: at most {MAX_ROWS_PER_HOUR:,} rows are written per hour. "
            f"Try again in {minutes} minute{'' if minutes == 1 else 's'}"
        ),
    )


def _write_test_row(
    notifier: QueuedNotifier[object], owner_id: OwnerId, text: str, *, now: int,
) -> None:
    """Write *text*, which counts as one row of the owner's hour once it may be written.

    Raises:
        QueuedSendError: It was not written, or may not have been.
    """
    if not notifier.counts_rows:
        notifier.write_test(text)
        return
    with connect() as conn:
        queue = OwnedTradeQueue(conn, owner_id)
        room_at = queue.count_rows(1, now=now)
        if room_at is not None:
            raise _hourly_limit_reached(room_at - now)
        try:
            notifier.write_test(text)
        except QueuedSendError as error:
            if error.outcome != "no_answer":
                _give_back_row(queue, counted_at=now)
            raise


def _give_back_row(queue: OwnedTradeQueue, *, counted_at: int) -> None:
    try:
        queue.give_back_rows(1, counted_at=counted_at)
    except sqlite3.Error as exc:
        log.error(
            "A test row that was not written stays counted for an hour (%s)", type(exc).__name__,
        )


def send_test(
    record: NotifierRecord,
    broker: RelayName,
    relay_id: RelayId,
    *,
    clock: Callable[[], float] = time.time,
) -> NotifierTestResult:
    """Deliver one clearly-marked test and report what happened.

    A payload sent as the relay *broker* and *relay_id*. A notifier that
    writes trades in parts is given a text instead: a Google Sheet gets one
    row with it.

    The payload carries no trades, so a receiver that books trades cannot
    record a fake one. It bypasses ``notify()`` on purpose: no retries, no
    audit-log entry and no alert email for a test.

    Blocking (HTTP, up to the notifier's timeout) — call from a worker thread.
    Never raises.
    """
    sent_at = now_iso()
    started = time.monotonic()
    ok = False
    try:
        notifier = build_notifier(record)
        if isinstance(notifier, QueuedNotifier):
            _write_test_row(
                notifier, record.owner_id,
                f"RelayPort test sent {sent_at} from the web console — not a trade",
                now=int(clock()),
            )
        else:
            notifier.send(WebhookPayloadTrades(
                broker=broker,
                relayId=relay_id,
                data=[],
                errors=[
                    f"RelayPort test delivery sent {sent_at} from the web console — "
                    "not a real error, and this payload carries no trades."
                ],
            ))
    except NotifierSendError as exc:
        # Never the message: it can hold the destination.
        detail = exc.test_detail
        log.info(
            "Test delivery to notifier %s %s: %s",
            record.id, "rejected" if exc.was_rejected else "failed", exc.reason,
        )
    except Exception:
        log.exception("Test delivery to notifier %s failed unexpectedly", record.id)
        detail = "Unexpected error — see the relay logs"
    else:
        ok = True
        detail = "Delivered"
    return NotifierTestResult(
        ok=ok,
        detail=detail,
        durationMs=int((time.monotonic() - started) * 1000),
    )
