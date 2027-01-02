"""What the tests of a webhook send share: the call to the receiver, and its answers."""

from collections.abc import Mapping

from relay_core.notifier.webhook.exchange import ReceiverAnswer

# Where a test replaces the request to the receiver (``unittest.mock.patch``).
POST_TO_RECEIVER = "relay_core.notifier.webhook.notifier.post_to_receiver"


def receiver_answer(
    status: int = 200,
    *,
    reason_phrase: str = "",
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    is_body_cut: bool = False,
) -> ReceiverAnswer:
    """Build the answer of a receiver, as ``post_to_receiver`` returns it."""
    return ReceiverAnswer(
        status=status,
        reason_phrase=reason_phrase,
        headers={name.lower(): value for name, value in (headers or {}).items()},
        body=body,
        is_body_cut=is_body_cut,
    )
