"""The email about errors that no notifier of a relay can carry.

A fill that cannot be read is skipped, and the payload's ``errors`` say so.
A notifier that writes one row per trade (``QueuedNotifier``) has no place
for them. When a relay has no other kind of notifier, its owner is told by
email instead: a trade that was skipped must not go unnoticed.

The engines call this, not ``notify()``: most of these errors come without
a new fill, and never reach it. A relay with a webhook is left as it is, and
so is one without any enabled notifier, which sends nothing at all.

The email holds a count, never the text of an error, which can quote a
trade. The engines log each error.
"""

import logging
import threading
import time
from collections.abc import Callable, Sequence

from relay_core.deliveries.trade_queue.alerts import alert_owner
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.queued_notifier import QueuedNotifier
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

log = logging.getLogger("unsent_errors")

# The poller finds the same errors again at every poll, for as long as the
# broker's report holds them.
EMAIL_INTERVAL_S = 24 * 3600


class UnsentErrorEmails:
    """At most one email per relay and day. In memory: a restart may send one more."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._last_email_at: dict[tuple[OwnerId, RelayId], float] = {}

    def tell_owner(
        self,
        errors: Sequence[str],
        notifiers: Sequence[BaseNotifier],
        *,
        relay_id: RelayId,
        owner_id: OwnerId | None,
    ) -> None:
        """Email the relay's owner about *errors*, if none of *notifiers* carried them.

        *notifiers* are the relay's enabled ones. Never raises. Blocking
        (HTTP): call it from a worker thread, and never between a send and
        the mark of its fills.
        """
        if not errors or owner_id is None or not notifiers:
            return
        if not all(isinstance(notifier, QueuedNotifier) for notifier in notifiers):
            return
        key = (owner_id, relay_id)
        now = self._clock()
        with self._lock:
            last = self._last_email_at.get(key)
            if last is not None and now - last < EMAIL_INTERVAL_S:
                return
            # Before the email leaves: the poller and the listener can both be here.
            self._last_email_at[key] = now
        try:
            result = alert_owner(
                owner_id,
                subject=f"[relayport] ({relay_id}) {len(errors)} error(s) while reading trades",
                body=_build_body(relay_id, len(errors)),
                key=f"unsent-errors:{owner_id}:{relay_id}",
            )
        except Exception as exc:
            log.error("[%s] The email about errors failed (%s)", relay_id, type(exc).__name__)
            result = "failed"
        if result == "failed":
            with self._lock:
                if self._last_email_at.get(key) == now:
                    del self._last_email_at[key]


def _build_body(relay_id: RelayId, error_count: int) -> str:
    return (
        f"Relay:  {relay_id}\n"
        f"Errors: {error_count}\n"
        "\n"
        "RelayPort could not read everything the broker sent. A trade may have been "
        "skipped, or sent without its exchange rate. The notifiers of this relay write "
        "trades only, so the errors reached none of them.\n"
        "\n"
        "The errors are not in this email (they may contain account data). They are in "
        "the relay's logs:\n"
        "  make logs S=relays\n"
        "\n"
        "At most one email of this kind is sent per relay and day.\n"
    )


# Shared by the poller and the listener of every relay.
UNSENT_ERROR_EMAILS = UnsentErrorEmails()
