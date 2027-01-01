"""What a change to a notifier does to its waiting trades.

Called by the code that saves or deletes a notifier, or repairs what it
writes through, right after its own commit to the console db, and when the
owner of a notifier asks for a try. The two files
cannot be written in one transaction, so each function here can fail or be
skipped by a crash: the upkeep pass then does the same within a minute
(deleted notifiers, the days a trade is kept, an error of the code that its
owner does not want saved), the job in ``failing_notifiers`` forgets the
failures of a notifier that was turned on, and a failed "try at once" only
means the next try comes on schedule.

Bound to one owner throughout: nothing here reads another owner's rows.
"""

import logging
import sqlite3
import time
from typing import Literal

from relay_core.owner_id import OwnerId
from relay_core.versioned_db import SchemaVersionError

from ..store import connect
from .store import DELETED_NOTIFIER_ERROR, OwnedTradeQueue
from .wake import wake_trade_queue

log = logging.getLogger("deliveries.trade_queue")

# What became of an owner's request to try a notifier's waiting trades now.
#   trying — they are due now.
#   send_unanswered — a part was sent and has no answer, or none yet: nothing changed.
#   queue_not_writable — the deliveries db could not be written: nothing changed.
RequestedTryOutcome = Literal["trying", "send_unanswered", "queue_not_writable"]


def try_waiting_trades_at_once(
    owner_id: OwnerId, notifier_id: str, *, keep_unsent_days: int | None,
    is_turned_on: bool = False, forgets_code_error: bool = False,
) -> None:
    """Have the notifier's waiting trades tried now, with its current settings.

    For a queued notifier that was just saved, or whose account was connected
    again: its owner may have fixed it.
    *keep_unsent_days* is how long it now keeps unsent trades, None to leave
    until when they are kept as it is. *is_turned_on* says that it was off
    until now: its earlier failures are forgotten. *forgets_code_error* says that
    its owner does not want the last error of its code saved: the one that is
    stored is deleted. Blocking (SQLite). Never raises.
    """
    try:
        with connect() as conn:
            queue = OwnedTradeQueue(conn, owner_id)
            if keep_unsent_days is not None:
                queue.apply_keep_unsent_days(notifier_id, keep_unsent_days)
            waiting_count = queue.try_at_once(
                notifier_id, now=int(time.time()), is_turned_on=is_turned_on,
            )
            if forgets_code_error:
                # Last: an attempt that began before the save can store none any more.
                queue.forget_code_error(notifier_id)
    except (sqlite3.Error, OSError, SchemaVersionError) as exc:
        # The type only: the message can hold a file path.
        log.error(
            "The waiting trades of notifier %s could not be made due (%s) — "
            "they are tried on schedule",
            notifier_id, type(exc).__name__,
        )
        return
    if waiting_count:
        wake_trade_queue()


def try_waiting_trades_on_request(owner_id: OwnerId, notifier_id: str) -> RequestedTryOutcome:
    """Have the notifier's waiting trades tried now, because its owner asked.

    Unlike a save, this leaves alone a notifier with a part that was sent
    without an answer: a request can be repeated at once, and three sends in
    a row without an answer give a part up. Blocking (SQLite). Never raises.
    """
    try:
        with connect() as conn:
            waiting_count = OwnedTradeQueue(conn, owner_id).try_at_once(
                notifier_id, now=int(time.time()), unless_send_unanswered=True,
            )
    except (sqlite3.Error, OSError, SchemaVersionError) as exc:
        # The type only: the message can hold a file path.
        log.error(
            "The waiting trades of notifier %s could not be made due on request (%s)",
            notifier_id, type(exc).__name__,
        )
        return "queue_not_writable"
    if waiting_count is None:
        return "send_unanswered"
    if waiting_count:
        wake_trade_queue()
    return "trying"


def end_waiting_trades_of_deleted_notifier(owner_id: OwnerId, notifier_id: str) -> None:
    """Delete the trades that wait for a notifier that was just deleted.

    Blocking (SQLite). Never raises: the upkeep pass ends what this could
    not.
    """
    try:
        with connect() as conn:
            queue = OwnedTradeQueue(conn, owner_id)
            ended_count = queue.end_deliveries_of_notifier(
                notifier_id, error=DELETED_NOTIFIER_ERROR, reports_loss=False,
                now=int(time.time()),
            )
            queue.forget_notifier(notifier_id)
    except (sqlite3.Error, OSError, SchemaVersionError) as exc:
        log.error(
            "Notifier %s was deleted, but its waiting trades could not be ended (%s) — "
            "the next upkeep pass ends them",
            notifier_id, type(exc).__name__,
        )
        return
    if ended_count:
        log.warning(
            "Notifier %s was deleted — %d waiting delivery(ies) ended",
            notifier_id, ended_count,
        )
