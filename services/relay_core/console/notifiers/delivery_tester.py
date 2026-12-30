"""Test delivery — one marked payload sent to a notifier on request."""

import logging
import time

from relay_core.notifier.base import NotifierSendError
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.queued_notifier import QueuedNotifier
from relay_core.notifier.records import NotifierRecord, build_notifier, now_iso
from relay_core.relay_id import RelayId
from shared import RelayName

from ..models import NotifierTestResult

log = logging.getLogger("console.notifiers.delivery_tester")


def send_test(
    record: NotifierRecord, broker: RelayName, relay_id: RelayId,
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
            notifier.write_test(
                f"RelayPort test sent {sent_at} from the web console — not a trade",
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
