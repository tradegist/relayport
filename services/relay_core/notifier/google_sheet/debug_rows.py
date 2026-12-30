"""Rows sent to the debug inbox instead of Google, while ``DEBUG_WEBHOOK_PATH`` is set."""

from collections.abc import Sequence

import httpx

from relay_core.user_code_sandbox.reply import Cell

from ..queued_notifier import QueuedSendError

_TIMEOUT_S = 10.0


def send_rows_to_debug_inbox(
    url: str, rows: Sequence[Sequence[Cell]], *, notifier_id: str, limit_s: float | None,
) -> None:
    """Post *rows* to the debug inbox at *url*.

    Raises:
        QueuedSendError: When it did not take them, or did not answer.
    """
    timeout_s = _TIMEOUT_S if limit_s is None else min(_TIMEOUT_S, limit_s)
    try:
        response = httpx.post(
            url,
            json={
                "notifier": "google_sheet",
                "notifierId": notifier_id,
                "rows": [list(row) for row in rows],
            },
            timeout=timeout_s,
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise QueuedSendError(
            "The debug inbox was not reached", reason=f"Debug inbox: {type(exc).__name__}",
            outcome="not_sent", cause="destination",
            owner_detail="The debug inbox cannot be reached",
        ) from None
    except httpx.HTTPError as exc:
        raise QueuedSendError(
            "The debug inbox did not answer", reason=f"Debug inbox: {type(exc).__name__}",
            outcome="no_answer", cause="destination",
            owner_detail="The debug inbox did not answer",
        ) from None
    if not response.is_success:
        raise QueuedSendError(
            "The debug inbox refused the rows",
            reason=f"Debug inbox: HTTP {response.status_code}",
            outcome="refused", cause="destination",
            owner_detail=f"The debug inbox answered HTTP {response.status_code}",
        )
