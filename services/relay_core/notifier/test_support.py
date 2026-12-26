"""Shared helpers for the tests that dispatch to notifiers.

Named ``test_*`` so that it stays out of the Docker image like every other
test file. It holds no tests.
"""

from relay_core.notifier.base import NotifierSendError


def rejected_with(status: int) -> NotifierSendError:
    """What a webhook notifier raises when its receiver answers *status*."""
    return NotifierSendError(
        f"HTTP {status} from https://example.com/hook?token=abc",
        reason=f"HTTP {status}", test_detail=f"HTTP {status}", was_rejected=True,
        can_retry_now=status >= 500, can_retry_later=status >= 500,
    )


def not_reached(kind: str = "ConnectError") -> NotifierSendError:
    """What a webhook notifier raises when its receiver gives no answer."""
    return NotifierSendError(
        f"{kind}: cannot reach https://example.com/hook?token=abc",
        reason=kind, test_detail=f"Could not reach the destination ({kind})",
        was_rejected=False, can_retry_now=True, can_retry_later=True,
    )


def failure_with_retry_answers(*, can_retry_now: bool, can_retry_later: bool) -> NotifierSendError:
    """A rejected send whose two retry answers are chosen by the test, so that they can differ."""
    return NotifierSendError(
        "over the quota", reason="Over the quota", test_detail="Over the quota",
        was_rejected=True, can_retry_now=can_retry_now, can_retry_later=can_retry_later,
    )
