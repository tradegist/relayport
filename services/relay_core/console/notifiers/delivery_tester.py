"""Test delivery — one marked payload sent to a notifier on request."""

import logging
import time

import httpx

from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.records import NotifierRecord, build_notifier, now_iso
from relay_core.relay_id import RelayId
from shared import RelayName, safe_http_error_context

from ..models import NotifierTestResult

log = logging.getLogger("console.notifiers.delivery_tester")


def send_test(
    record: NotifierRecord, broker: RelayName, relay_id: RelayId,
) -> NotifierTestResult:
    """Deliver one clearly-marked test payload and report what happened.

    *broker* and *relay_id* are the relay the payload is sent as.

    The payload carries no trades, so a receiver that books trades cannot
    record a fake one. It bypasses ``notify()`` on purpose: no retries, no
    audit-log entry and no alert email for a test.

    Blocking (HTTP, up to the notifier's timeout) — call from a worker thread.
    Never raises.
    """
    sent_at = now_iso()
    payload = WebhookPayloadTrades(
        broker=broker,
        relayId=relay_id,
        data=[],
        errors=[
            f"RelayPort test delivery sent {sent_at} from the web console — "
            "not a real error, and this payload carries no trades."
        ],
    )
    started = time.monotonic()
    ok = False
    try:
        build_notifier(record).send(payload)
    except httpx.HTTPStatusError as exc:
        response = exc.response
        detail = f"HTTP {response.status_code} {response.reason_phrase}".strip()
        context = safe_http_error_context(response)
        if context:
            detail = f"{detail} — {context}"
        log.info(
            "Test delivery to notifier %s rejected: HTTP %d", record.id, response.status_code,
        )
    except httpx.HTTPError as exc:
        # Type only: the message of a transport error embeds the full URL.
        detail = f"Could not reach the destination ({type(exc).__name__})"
        log.info("Test delivery to notifier %s failed: %s", record.id, type(exc).__name__)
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
