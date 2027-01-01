"""What the trade queue knows about a notifier, for the console's answers.

For every type of notifier that uses the queue (``QueuedNotifier``); none is
named here. ``conversion.py`` puts the status into the notifier's API view.

An open console keeps asking for it, so no notifier is built to answer: the
stored record has its settings for the queue (``trade_queue_settings``).
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Collection
from dataclasses import dataclass

from relay_core.console_db.notifiers import RelayPortPause
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.trade_queue.code_error import SavedCodeError
from relay_core.deliveries.trade_queue.failing_notifiers.rules import (
    find_failing_notifier,
    to_epoch,
)
from relay_core.deliveries.trade_queue.store import (
    LastProblem,
    LimitWait,
    NotifierQueueState,
    OwnedTradeQueue,
    find_limit_wait_in,
    find_server_problem_in,
)
from relay_core.encryption.stored_value import StoredValueError
from relay_core.notifier.base_record import TradeQueueSettings
from relay_core.notifier.records import NotifierRecord
from relay_core.owner_id import OwnerId
from relay_core.versioned_db import SchemaVersionError

from ..api import to_iso
from ..models import (
    NotifierCodeError,
    NotifierCodeLine,
    NotifierCodeStackFrame,
    NotifierLimitWait,
    NotifierPauseByRelayPort,
    NotifierProblem,
)

log = logging.getLogger("console.notifiers.queue_status")

# How long a request to try the waiting trades waits to learn what became of
# the try, and how often it looks. A write of one part takes a few seconds.
_TRY_OUTCOME_WAIT_S = 10.0
_TRY_OUTCOME_LOOK_INTERVAL_S = 0.5

_SERVER_PROBLEM = (
    "A problem of this RelayPort keeps the trades from being written. Its administrator was told"
)


@dataclass(frozen=True, slots=True)
class TradeQueueStatus:
    """What the trade queue knows about a notifier, for its owner."""

    last_problem: NotifierProblem | None
    # None when it cannot be read.
    waiting_trade_count: int | None
    # The limit that they wait for. None when there is none, and when it cannot be read.
    limit_wait: NotifierLimitWait | None = None
    # None when none is kept, and when it cannot be read.
    last_code_error: NotifierCodeError | None = None
    # When RelayPort pauses the notifier unless a trade is written, once its
    # owner had to be warned. None too when it cannot be read.
    pauses_at: str | None = None


UNKNOWN_QUEUE_STATUS = TradeQueueStatus(last_problem=None, waiting_trade_count=None)
NEW_NOTIFIER_QUEUE_STATUS = TradeQueueStatus(last_problem=None, waiting_trade_count=0)


def to_notifier_pause(pause: RelayPortPause | None) -> NotifierPauseByRelayPort | None:
    return None if pause is None else NotifierPauseByRelayPort(
        at=pause.paused_at, afterDays=pause.after_days,
    )


def _to_notifier_problem(problem: LastProblem) -> NotifierProblem:
    return NotifierProblem(
        message=_SERVER_PROBLEM if problem.is_server_problem else problem.message,
        at=to_iso(problem.at),
    )


def _to_notifier_code_error(error: SavedCodeError) -> NotifierCodeError:
    return NotifierCodeError(
        whatFailed=error.detail.what_failed,
        message=error.detail.message,
        line=error.detail.line,
        stack=[
            NotifierCodeStackFrame(functionName=frame.function_name, line=frame.line)
            for frame in error.detail.stack
        ],
        codeLines=[
            NotifierCodeLine(line=code_line.line, text=code_line.text)
            for code_line in error.detail.code_lines
        ],
        at=to_iso(error.at),
    )


def _is_before_turning_on(
    problem: LastProblem | SavedCodeError, turned_on_at: str | None,
) -> bool:
    """Whether *problem* is older than the notifier's last start, and so says nothing of it now."""
    return turned_on_at is not None and problem.at < to_epoch(turned_on_at)


def _to_limit_wait(wait: LimitWait | None) -> NotifierLimitWait | None:
    return None if wait is None else NotifierLimitWait(limit=wait.limit, until=to_iso(wait.until))


def _find_pause_time(
    record: NotifierRecord,
    state: NotifierQueueState,
    *,
    keep_unsent_days: int,
    now: int,
) -> str | None:
    """Return after when RelayPort pauses the notifier. None when its owner need not know yet."""
    if not record.enabled:
        return None
    failing = find_failing_notifier(
        state, turned_on_at=record.turned_on_at, keep_unsent_days=keep_unsent_days,
    )
    if failing is None or failing.pauses_at is None or failing.is_warning_outdated(now):
        return None
    return to_iso(failing.pauses_at)


def _read_queue_status(
    queue: OwnedTradeQueue,
    record: NotifierRecord,
    settings: TradeQueueSettings,
    *,
    includes_server_problem: bool,
    now: int,
) -> TradeQueueStatus:
    """Read what the queue knows about one notifier. Its row of the queue is read once.

    Raises:
        sqlite3.Error: When the deliveries db cannot be read.
        StoredValueError: When what is stored cannot be read.
    """
    notifier_id = record.id
    if settings.saves_last_code_error:
        state, code_error = queue.get_notifier_state_and_code_error(notifier_id)
    else:
        state, code_error = queue.get_notifier_state(notifier_id), None
    problem = find_server_problem_in(state) if includes_server_problem else None
    if problem is None:
        problem = queue.find_last_delivery_problem(notifier_id)
    if problem is not None and _is_before_turning_on(problem, record.turned_on_at):
        problem = None
    if code_error is not None and _is_before_turning_on(code_error, record.turned_on_at):
        code_error = None
    waiting_trade_count = queue.count_waiting_trades(notifier_id)
    return TradeQueueStatus(
        last_problem=None if problem is None else _to_notifier_problem(problem),
        last_code_error=None if code_error is None else _to_notifier_code_error(code_error),
        waiting_trade_count=waiting_trade_count,
        # A hold can outlast the trades that waited.
        limit_wait=None if waiting_trade_count == 0 else _to_limit_wait(
            find_limit_wait_in(state, now=now),
        ),
        pauses_at=_find_pause_time(
            record, state, keep_unsent_days=settings.keep_unsent_days, now=now,
        ),
    )


def read_queue_statuses_from(
    conn: sqlite3.Connection,
    owner_id: OwnerId,
    records: Collection[NotifierRecord],
    *,
    includes_server_problem: bool = True,
) -> dict[str, TradeQueueStatus]:
    """What the trade queue knows about each notifier that uses it, by its id.

    *conn* is a connection to the deliveries db, opened in this thread.

    Without *includes_server_problem*, the last problem is that of a
    delivery even while a server problem holds the notifier back. A problem and
    an error of the code from before the notifier was turned on are left out.
    Those read so far when the deliveries db cannot be read: the notifiers must
    still load. Never raises for that.
    """
    now = int(time.time())
    statuses: dict[str, TradeQueueStatus] = {}
    try:
        queue = OwnedTradeQueue(conn, owner_id)
        for record in records:
            settings = record.trade_queue_settings
            if settings is not None:
                statuses[record.id] = _read_queue_status(
                    queue, record, settings,
                    includes_server_problem=includes_server_problem, now=now,
                )
    except (sqlite3.Error, OSError, SchemaVersionError, StoredValueError):
        log.exception("Console: cannot read the trade queue from the deliveries db")
    return statuses


def read_queue_statuses_sync(
    owner_id: OwnerId,
    records: Collection[NotifierRecord],
    *,
    includes_server_problem: bool = True,
) -> dict[str, TradeQueueStatus]:
    """``read_queue_statuses_from`` on a connection of its own. Blocking (SQLite).

    The deliveries db is not opened when no notifier of *records* uses the
    queue. Empty when it cannot be opened.
    """
    if all(record.trade_queue_settings is None for record in records):
        return {}
    try:
        with connect_deliveries_db() as conn:
            return read_queue_statuses_from(
                conn, owner_id, records, includes_server_problem=includes_server_problem,
            )
    except (sqlite3.Error, OSError, SchemaVersionError):
        log.exception("Console: cannot read the trade queue from the deliveries db")
        return {}


async def read_queue_status(
    record: NotifierRecord, *, includes_server_problem: bool = True,
) -> TradeQueueStatus:
    statuses = await asyncio.to_thread(
        read_queue_statuses_sync, record.owner_id, [record],
        includes_server_problem=includes_server_problem,
    )
    return statuses.get(record.id, UNKNOWN_QUEUE_STATUS)


def _shows_outcome_of_try(before: TradeQueueStatus, now: TradeQueueStatus) -> bool:
    """Whether the queue shows what became of a try that was asked for after *before*.

    *before* holds no server problem: asking for the try ends that
    one, whatever becomes of the try. One in *now* is therefore a new one.
    """
    if now.waiting_trade_count is None or before.waiting_trade_count is None:
        # The queue cannot be read: waiting would tell nothing.
        return True
    return (
        # Nothing waits any more.
        now.waiting_trade_count == 0
        # A part was written.
        or now.waiting_trade_count < before.waiting_trade_count
        # A limit keeps the try from being made for now.
        or now.limit_wait is not None
        # It failed again, or what had failed no longer waits.
        or now.last_problem != before.last_problem
    )


async def wait_for_outcome_of_try(
    record: NotifierRecord, before: TradeQueueStatus,
) -> TradeQueueStatus:
    """Return what the queue knows once it shows what became of a try.

    The worker writes in threads of its own, so its outcome is read from the
    queue. After ``_TRY_OUTCOME_WAIT_S`` the answer is what the queue knows
    then: the try may still be going on. No lock and no thread is held
    meanwhile.
    """
    ends_at = time.monotonic() + _TRY_OUTCOME_WAIT_S
    while True:
        status = await read_queue_status(record)
        if _shows_outcome_of_try(before, status) or time.monotonic() >= ends_at:
            return status
        await asyncio.sleep(_TRY_OUTCOME_LOOK_INTERVAL_S)
