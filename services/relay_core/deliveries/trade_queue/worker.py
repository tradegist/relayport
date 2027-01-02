"""The threads that write the waiting trades, one part at a time per owner.

Each thread repeats: claim an owner that has something due and that no
other thread works for, write one part for one of that owner's notifiers,
release the owner. Of the owners that are due, the one served longest ago is
next, and an owner's notifiers take turns in the same way. So an owner with
thousands of trades waiting, slow code or a slow destination holds up one
thread for one part, and never another owner's turn for longer than that.

The threads are the worker's own. A write can wait a minute for an answer,
and the threads of ``asyncio.to_thread`` are the ones polls and the API use.

Writing a part:

    1. The notifier is read as it is stored now.
    2. The limits are checked: the place of a write, then the owner's rows of
       the hour. Over one, the whole notifier waits until there is room, and
       nothing was run or asked for it.
    3. ``prepare_part`` builds what will be sent. Nothing leaves the relay.
    4. ``begin_send`` commits that the part is about to be sent. Not when the
       notifier was saved or paused since step 1: the part is then due again.
    5. ``write_part`` sends it: the only step with an effect outside.
    6. The outcome is committed: the part deleted and its trades counted, or
       the failure recorded.

Whatever comes after step 3, ``release_part`` gives back what it took. A
failure that says "at once" (a token that ended a moment ago) has the steps
from 2 on done once more, with a commit of its own before the second write.

A crash between 4 and 6 leaves a part that says "a send got no answer".
Nobody can know whether it was written, so it is sent again, and after
``MAX_UNANSWERED_SENDS`` in a row it is given up. A commit of step 6 that
fails is repeated until it succeeds, while the owner stays claimed: sending
that owner's next part first could write this one twice.

A turn uses one connection to the deliveries db and one to the console db,
each opened by the first step that needs it, in the thread of the turn, and
closed at its end. Every write commits on its own. What follows a failure, a
commit that is repeated or a notifier that is held back, gets a new one.
"""

import contextlib
import logging
import math
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from relay_core.console_db.connection import share_console_db_connection
from relay_core.encryption.stored_value import StoredValueError
from relay_core.notifier.debug_inbox import debug_webhook_url
from relay_core.notifier.queued_notifier import (
    PartMustWaitError,
    PreparedPartT,
    QueuedNotifier,
    QueuedSendError,
    QueuedTrade,
    WritePlace,
)
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import SchemaVersionError

from ..store import DeliveryKey, connect, init_db, share_deliveries_connection
from .alerts import first_failure_email, send_owner_email_if_due, tell_host_of_server_failure
from .all_owners import (
    UNREADABLE_ERROR,
    DueNotifier,
    find_next_wait_end_of_all_owners,
    list_due_notifiers_of_all_owners,
)
from .limits import (
    FIRST_FAILURE_EMAIL_INTERVAL_S,
    MAX_UNANSWERED_SENDS,
    NOT_SENDABLE_RETRY_DELAY_S,
    SERVER_FAILURE_RETRY_DELAY_S,
    WORKER_LOOK_INTERVAL_S,
    WORKER_THREAD_COUNT,
    pause_after_days,
    retry_delay_s,
    unanswered_send_delay_s,
)
from .notifier_lookup import LoadNotifier, StoredNotifier, load_stored_notifier
from .store import (
    DELETED_NOTIFIER_ERROR,
    NO_ANSWER_ERROR,
    HoldCause,
    OwnedTradeQueue,
    SendEnd,
    StoredPart,
    UnreadablePartError,
    WaitingDelivery,
)

log = logging.getLogger("deliveries.trade_queue")

NOT_QUEUED_NOTIFIER_ERROR = "Notifier does not use the trade queue"
DEBUG_INBOX_OFF_ERROR = "Queued for the debug inbox; DEBUG_WEBHOOK_PATH is now unset"

# The due deliveries of a notifier that are looked at to find one to write.
_DUE_DELIVERIES_PER_LOOK = 200
_COMMIT_RETRY_DELAY_S = 2.0

_ResultT = TypeVar("_ResultT")


@dataclass(frozen=True, slots=True)
class _PartResult:
    """What became of one try of a part."""

    # It can be prepared and written once more at once.
    may_try_again: bool = False
    # It was written, or nobody knows: its rows stay counted.
    may_be_written: bool = False


_NOT_WRITTEN = _PartResult()
_MAY_BE_WRITTEN = _PartResult(may_be_written=True)


class OwnerTurnLog:
    """When each owner last had a turn that got an answer about a trade.

    The upkeep thread reads it to tell a trade that waits behind its own
    owner's backlog from one that nobody serves. In memory: after a start,
    every owner counts as served at that moment.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._lock = threading.Lock()
        self._started_at = int(clock())
        self._last_answer_at: dict[OwnerId, int] = {}

    def record_answer(self, owner_id: OwnerId, now: int) -> None:
        with self._lock:
            self._last_answer_at[owner_id] = now

    def last_answer_at(self, owner_id: OwnerId) -> int:
        with self._lock:
            return self._last_answer_at.get(owner_id, self._started_at)


class ThreadWakes:
    """Wakes the threads that wait for work, one for each thing to do.

    A thread that is woken reads every due delivery, so a new delivery wakes
    one thread and not all of them. A wake that no thread waited for is kept
    for the next one that would wait, up to one for each thread.
    """

    def __init__(self, thread_count: int) -> None:
        self._thread_count = thread_count
        self._changed = threading.Condition()
        self._pending_count = 0

    def wake_one(self) -> None:
        with self._changed:
            self._pending_count = min(self._pending_count + 1, self._thread_count)
            self._changed.notify()

    def wake_all(self) -> None:
        with self._changed:
            self._pending_count = self._thread_count
            self._changed.notify_all()

    def wait(self, limit_s: float) -> bool:
        """Wait for a wake, for *limit_s* at most, and take it. False when none came."""
        with self._changed:
            was_woken = self._changed.wait_for(lambda: self._pending_count > 0, timeout=limit_s)
            if was_woken:
                self._pending_count -= 1
            return was_woken


class TradeQueueWorker:
    """Writes the waiting trades (see the module docstring)."""

    def __init__(
        self,
        *,
        load_notifier: LoadNotifier = load_stored_notifier,
        clock: Callable[[], float] = time.time,
        turn_log: OwnerTurnLog | None = None,
        thread_count: int = WORKER_THREAD_COUNT,
        look_interval_s: float = WORKER_LOOK_INTERVAL_S,
        commit_retry_delay_s: float = _COMMIT_RETRY_DELAY_S,
    ) -> None:
        self._load_notifier = load_notifier
        self._clock = clock
        self.turn_log = turn_log or OwnerTurnLog(clock)
        self._thread_count = thread_count
        self._look_interval_s = look_interval_s
        self._commit_retry_delay_s = commit_retry_delay_s
        self._claim_lock = threading.Lock()
        self._busy_owner_ids: set[OwnerId] = set()
        # Counters, not times: two turns never compare equal.
        self._turn_count = 0
        self._last_turn_of_owner: dict[OwnerId, int] = {}
        self._last_turn_of_notifier: dict[tuple[OwnerId, str], int] = {}
        self._wakes = ThreadWakes(thread_count)
        self._is_stopping = threading.Event()
        self._threads: list[threading.Thread] = []

    # ── Threads ──────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the threads. Once per worker."""
        if self._threads:
            raise RuntimeError("The trade queue's worker already runs")
        for number in range(self._thread_count):
            # Daemon: a kill is handled like a crash, and an orderly stop
            # goes through ``stop``.
            thread = threading.Thread(
                target=self._work_until_stopped, name=f"trade-queue-{number}", daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def wake(self) -> None:
        """Have a thread look for due trades now."""
        self._wakes.wake_one()

    def stop(self, wait_s: float) -> bool:
        """Begin no new write, and wait up to *wait_s* for those going on.

        Returns True when every thread ended in time. A write that is still
        going on when the process ends is handled like a crash.
        """
        self._is_stopping.set()
        self._wakes.wake_all()
        ends_at = time.monotonic() + wait_s
        for thread in self._threads:
            thread.join(max(ends_at - time.monotonic(), 0))
        return not any(thread.is_alive() for thread in self._threads)

    def _work_until_stopped(self) -> None:
        while not self._is_stopping.is_set():
            try:
                did_work = self.work_once()
            except Exception as exc:
                # The type only: a message can quote a stored value.
                log.error("Trade queue: a look for due trades failed (%s)", type(exc).__name__)
                did_work = False
            if not did_work:
                self._wakes.wait(self._time_to_next_look_s())

    def _time_to_next_look_s(self) -> float:
        """How long to wait when nothing is due: less when a turn or a limit ends sooner."""
        try:
            now = self._clock()
            with connect() as conn:
                wait_end = find_next_wait_end_of_all_owners(conn, int(now))
        except (sqlite3.Error, OSError, SchemaVersionError) as exc:
            log.error("Trade queue: the next wait cannot be read (%s)", type(exc).__name__)
            return self._look_interval_s
        if wait_end is None:
            return self._look_interval_s
        return min(self._look_interval_s, max(wait_end - now, 0.0))

    # ── One turn ─────────────────────────────────────────────────────

    def work_once(self) -> bool:
        """Give one owner a turn: at most one part. False when nobody was due.

        Blocking (SQLite, the user's code, the destination).
        """
        with share_deliveries_connection(), share_console_db_connection():
            return self._take_turn()

    def _take_turn(self) -> bool:
        claim = self._claim_owner()
        if claim is None:
            return False
        due, is_another_owner_due = claim
        if is_another_owner_due:
            # Another thread can serve that owner meanwhile. Only then: a thread
            # that is woken looks at every due delivery, and finds nothing to do
            # when this owner is the only one.
            self.wake()
        try:
            self._serve(due)
        except Exception as exc:
            log.error(
                "Trade queue: the turn of notifier %s failed unexpectedly (%s) — "
                "tried again in %d s",
                due.notifier_id, type(exc).__name__, SERVER_FAILURE_RETRY_DELAY_S,
            )
            self._hold_after_unexpected_error(due)
        finally:
            with self._claim_lock:
                self._busy_owner_ids.discard(due.owner_id)
        return True

    def _claim_owner(self) -> tuple[DueNotifier, bool] | None:
        """Pick the due notifier whose owner was served longest ago, and claim that owner.

        Returns it, and whether another owner is due that no thread works for.
        The claim is in memory, and only keeps two threads from working for
        one owner. What keeps a part from being sent twice is ``begin_send``.

        On a frequent path: every turn of every thread reads each due
        delivery here, once, while holding the lock of the claims.
        """
        with self._claim_lock:
            with connect() as conn:
                due = list_due_notifiers_of_all_owners(conn, int(self._clock()))
            candidates = [
                notifier for notifier in due if notifier.owner_id not in self._busy_owner_ids
            ]
            if not candidates:
                return None
            chosen = min(candidates, key=lambda notifier: (
                self._last_turn_of_owner.get(notifier.owner_id, 0),
                self._last_turn_of_notifier.get((notifier.owner_id, notifier.notifier_id), 0),
                notifier.oldest_due_at,
            ))
            self._busy_owner_ids.add(chosen.owner_id)
            self._turn_count += 1
            self._last_turn_of_owner[chosen.owner_id] = self._turn_count
            self._last_turn_of_notifier[(chosen.owner_id, chosen.notifier_id)] = self._turn_count
            is_another_owner_due = any(
                notifier.owner_id != chosen.owner_id for notifier in candidates
            )
            return chosen, is_another_owner_due

    def _hold_after_unexpected_error(self, due: DueNotifier) -> None:
        """Keep a notifier whose turn failed from being claimed again at once.

        On a new connection: that of the turn may be what failed.
        """
        try:
            with contextlib.closing(init_db()) as conn:
                queue = OwnedTradeQueue(conn, due.owner_id)
                queue.record_notifier_failure(
                    due.notifier_id, hold_cause="server",
                    try_round=queue.get_notifier_state(due.notifier_id).try_round,
                    now=int(self._clock()),
                )
        except (sqlite3.Error, OSError, SchemaVersionError) as exc:
            log.error(
                "Trade queue: notifier %s could not be held back (%s)",
                due.notifier_id, type(exc).__name__,
            )
            self._is_stopping.wait(self._commit_retry_delay_s)

    def _serve(self, due: DueNotifier) -> None:
        owner_id, notifier_id = due.owner_id, due.notifier_id
        now = int(self._clock())
        with connect() as conn:
            queue = OwnedTradeQueue(conn, owner_id)
            try_round = queue.get_notifier_state(notifier_id).try_round
            stored = self._load_notifier(owner_id, notifier_id)
            if stored is None:
                ended_count = queue.end_deliveries_of_notifier(
                    notifier_id, error=DELETED_NOTIFIER_ERROR, reports_loss=False, now=now,
                )
                queue.forget_notifier(notifier_id)
                log.warning(
                    "Trade queue: notifier %s was deleted — %d waiting delivery(ies) ended",
                    notifier_id, ended_count,
                )
                return
            notifier = stored.notifier
            if not isinstance(notifier, QueuedNotifier):
                queue.end_deliveries_of_notifier(
                    notifier_id, error=NOT_QUEUED_NOTIFIER_ERROR, reports_loss=False, now=now,
                )
                log.error(
                    "Trade queue: notifier %s does not use the queue — its waiting "
                    "deliveries were ended", notifier_id,
                )
                return
            if not stored.is_enabled:
                # Paused: its trades stay until their time is up.
                queue.postpone_deliveries(
                    notifier_id, relay_id=None, until=now + NOT_SENDABLE_RETRY_DELAY_S,
                    try_round=try_round, now=now,
                )
                return
            delivery = self._find_delivery_to_write(queue, stored, notifier_id, try_round, now)
            if delivery is not None:
                self._write_one_part(queue, notifier, delivery, try_round)

    def _find_delivery_to_write(
        self,
        queue: OwnedTradeQueue,
        stored: StoredNotifier,
        notifier_id: str,
        try_round: int,
        now: int,
    ) -> WaitingDelivery | None:
        """Return the oldest due delivery that can be written now.

        Those that cannot are put off for a minute, or ended when they were
        queued for the debug inbox and it is now off.
        """
        sends_to_debug_inbox = bool(debug_webhook_url())
        postponed_relay_ids: set[RelayId] = set()
        for delivery in queue.list_due_deliveries(
            notifier_id, now=now, limit=_DUE_DELIVERIES_PER_LOOK,
        ):
            key = delivery.key
            if key.relay_id in postponed_relay_ids:
                continue
            if delivery.has_debug_override and not sends_to_debug_inbox:
                # It may hold a made-up fill (make fake-fill): the
                # notifier's own destination must never receive it.
                queue.end_delivery(key, error=DEBUG_INBOX_OFF_ERROR, reports_loss=False, now=now)
                log.warning(
                    "Delivery %s: queued for the debug inbox and DEBUG_WEBHOOK_PATH is "
                    "now unset — dropped, not written by notifier %s",
                    key.delivery_id, notifier_id,
                )
                continue
            if not delivery.has_debug_override and sends_to_debug_inbox:
                # Queued for the notifier's own destination: it waits for it.
                queue.postpone_delivery(
                    key, until=now + NOT_SENDABLE_RETRY_DELAY_S, try_round=try_round,
                )
                continue
            if not stored.sends_for(key.relay_id):
                queue.postpone_deliveries(
                    notifier_id, relay_id=key.relay_id,
                    until=now + NOT_SENDABLE_RETRY_DELAY_S, try_round=try_round, now=now,
                )
                postponed_relay_ids.add(key.relay_id)
                continue
            return delivery
        return None

    # ── One part ─────────────────────────────────────────────────────

    def _write_one_part(
        self,
        queue: OwnedTradeQueue,
        notifier: QueuedNotifier[PreparedPartT],
        delivery: WaitingDelivery,
        try_round: int,
        *,
        is_second_try: bool = False,
    ) -> None:
        key = delivery.key
        owner_id = notifier.owner_id
        if owner_id is None:
            raise RuntimeError(f"Notifier {key.notifier_id} has no owner")
        part = self._read_first_part(queue, key)
        if part is None:
            return
        if part.unanswered_send_count >= MAX_UNANSWERED_SENDS:
            # The relay stopped after the last of them began.
            self._give_up_part(owner_id, key, part.part_number)
            return
        trades = [
            QueuedTrade(trade=trade, broker=part.broker, relay_id=key.relay_id)
            for trade in part.trades
        ]
        try:
            result = self._write_part_within_limits(
                queue, notifier, delivery, part, trades, owner_id, try_round,
                is_second_try=is_second_try,
            )
        except PartMustWaitError as wait:
            # The whole notifier: its next delivery would wait for the same.
            now = self._clock()
            queue.hold_for_wait(
                key.notifier_id, cause=wait.reached_limit or "turn",
                until=math.ceil(now + wait.wait_s), try_round=try_round, now=int(now),
            )
            return
        if result.may_try_again:
            self._write_one_part(queue, notifier, delivery, try_round, is_second_try=True)

    def _write_part_within_limits(
        self,
        queue: OwnedTradeQueue,
        notifier: QueuedNotifier[PreparedPartT],
        delivery: WaitingDelivery,
        part: StoredPart,
        trades: list[QueuedTrade],
        owner_id: OwnerId,
        try_round: int,
        *,
        is_second_try: bool,
    ) -> _PartResult:
        """Write the part within the limits: the place of a write, then the owner's rows.

        A place that cannot be taken for another reason than a limit is
        recorded as a failure of the part. A place that was taken is released
        whatever happens. The rows, which only a notifier that counts them
        takes, are given back when it is known that none was written: after a
        result that says so, and when the part must wait. Any other error
        leaves them counted.

        Raises:
            PartMustWaitError: A limit is reached or a turn did not come, or
                the destination refused the write because of a limit. Nothing
                was written.
        """
        try:
            place = notifier.take_write_place()
        except QueuedSendError as error:
            self._record_failure(queue, owner_id, delivery, error, try_round)
            return _NOT_WRITTEN
        try:
            if not notifier.counts_rows:
                return self._prepare_and_write(
                    queue, notifier, delivery, part, trades, place, owner_id, try_round,
                    is_second_try=is_second_try,
                )
            counted_at = int(self._clock())
            room_at = queue.count_rows(len(trades), now=counted_at)
            if room_at is not None:
                raise PartMustWaitError(room_at - counted_at, reached_limit="rows_per_hour")
            # The rows go back only when it is known that none was written.
            # Any other error leaves them counted: the part may be written.
            try:
                result = self._prepare_and_write(
                    queue, notifier, delivery, part, trades, place, owner_id, try_round,
                    is_second_try=is_second_try,
                )
            except PartMustWaitError:
                self._give_back_rows(queue, delivery.key, len(trades), counted_at)
                raise
            if not result.may_be_written:
                self._give_back_rows(queue, delivery.key, len(trades), counted_at)
            return result
        finally:
            place.release()

    def _give_back_rows(
        self, queue: OwnedTradeQueue, key: DeliveryKey, row_count: int, counted_at: int,
    ) -> None:
        try:
            queue.give_back_rows(row_count, counted_at=counted_at)
        except sqlite3.Error as exc:
            log.error(
                "Delivery %s: rows that were not written stay counted for an hour (%s)",
                key.delivery_id, type(exc).__name__,
            )

    def _prepare_and_write(
        self,
        queue: OwnedTradeQueue,
        notifier: QueuedNotifier[PreparedPartT],
        delivery: WaitingDelivery,
        part: StoredPart,
        trades: list[QueuedTrade],
        place: WritePlace,
        owner_id: OwnerId,
        try_round: int,
        *,
        is_second_try: bool,
    ) -> _PartResult:
        try:
            prepared = notifier.prepare_part(trades, place=place)
        except PartMustWaitError:
            raise
        except QueuedSendError as error:
            self._record_failure(queue, owner_id, delivery, error, try_round)
            return _NOT_WRITTEN
        except Exception as exc:
            self._record_failure(queue, owner_id, delivery, QueuedSendError(
                "prepare_part raised unexpectedly", reason=type(exc).__name__,
                outcome="not_sent", cause="trade",
            ), try_round)
            return _NOT_WRITTEN
        try:
            return self._write_prepared_part(
                queue, notifier, delivery, part, prepared, owner_id, try_round,
                is_second_try=is_second_try,
            )
        finally:
            notifier.release_part(prepared)

    def _write_prepared_part(
        self,
        queue: OwnedTradeQueue,
        notifier: QueuedNotifier[PreparedPartT],
        delivery: WaitingDelivery,
        part: StoredPart,
        prepared: PreparedPartT,
        owner_id: OwnerId,
        try_round: int,
        *,
        is_second_try: bool,
    ) -> _PartResult:
        """Send a part and commit what became of it.

        Raises:
            PartMustWaitError: The destination says that a limit is reached.
                It did not take the part.
        """
        key = delivery.key
        if self._is_stopping.is_set():
            return _NOT_WRITTEN
        if not queue.begin_send(
            key, part.part_number,
            seen_unanswered_send_count=part.unanswered_send_count, try_round=try_round,
            now=int(self._clock()),
        ):
            # Ended, expired or begun by another process since it was read, or
            # its notifier was saved or paused meanwhile.
            return _NOT_WRITTEN
        try:
            notifier.write_part(prepared)
        except PartMustWaitError:
            self._record_send_end(owner_id, key, part, "refused")
            raise
        except QueuedSendError as error:
            if error.can_retry_now and error.outcome != "no_answer" and not is_second_try:
                self._record_send_end(owner_id, key, part, error.outcome)
                log.info(
                    "Delivery %s: notifier %s tries a part once more (%s)",
                    key.delivery_id, key.notifier_id, error.reason,
                )
                return _PartResult(may_try_again=True)
            self._end_failed_send(queue, owner_id, delivery, part, error, try_round)
            return _MAY_BE_WRITTEN if error.outcome == "no_answer" else _NOT_WRITTEN
        except Exception as exc:
            # Nothing says that the request did not leave.
            self._end_failed_send(queue, owner_id, delivery, part, QueuedSendError(
                "write_part raised unexpectedly", reason=type(exc).__name__,
                outcome="no_answer", cause="destination",
                counts_towards_pause=True,
            ), try_round)
            return _MAY_BE_WRITTEN

        now = int(self._clock())
        self._commit_until_done(
            owner_id, lambda own: own.record_part_written(key, part.part_number, now=now),
        )
        self.turn_log.record_answer(owner_id, now)
        queue.record_notifier_success(key.notifier_id, now=now)
        log.info(
            "Delivery %s: part %d written by notifier %s (%d trade(s))",
            key.delivery_id, part.part_number, key.notifier_id, len(part.trades),
        )
        return _MAY_BE_WRITTEN

    def _read_first_part(self, queue: OwnedTradeQueue, key: DeliveryKey) -> StoredPart | None:
        part_number = queue.find_first_part_number(key)
        if part_number is None:
            return None
        try:
            return queue.read_part(key, part_number)
        except UnreadablePartError:
            log.error(
                "Delivery %s: part %d owed to notifier %s cannot be read — its trades "
                "are recorded as not delivered",
                key.delivery_id, part_number, key.notifier_id,
            )
            queue.record_part_lost(
                key, part_number, error=UNREADABLE_ERROR, now=int(self._clock()),
            )
            return None

    def _give_up_part(self, owner_id: OwnerId, key: DeliveryKey, part_number: int) -> None:
        now = int(self._clock())
        self._commit_until_done(
            owner_id,
            lambda own: own.record_part_lost(key, part_number, error=NO_ANSWER_ERROR, now=now),
        )
        log.error(
            "Delivery %s: part %d was sent %d times by notifier %s without an answer — "
            "given up; the destination may hold its trades",
            key.delivery_id, part_number, MAX_UNANSWERED_SENDS, key.notifier_id,
        )

    def _record_send_end(
        self, owner_id: OwnerId, key: DeliveryKey, part: StoredPart, end: SendEnd,
    ) -> int | None:
        """Commit how a send that did not write its part ended (see ``end_send``)."""
        unanswered_send_count = self._commit_until_done(
            owner_id, lambda own: own.end_send(key, part.part_number, end),
        )
        if end == "refused":
            self.turn_log.record_answer(owner_id, int(self._clock()))
        return unanswered_send_count

    def _end_failed_send(
        self,
        queue: OwnedTradeQueue,
        owner_id: OwnerId,
        delivery: WaitingDelivery,
        part: StoredPart,
        error: QueuedSendError,
        try_round: int,
    ) -> None:
        key = delivery.key
        unanswered_send_count = self._record_send_end(owner_id, key, part, error.outcome)
        min_delay_s = 0
        if error.outcome == "no_answer" and unanswered_send_count is not None:
            if unanswered_send_count >= MAX_UNANSWERED_SENDS:
                # Its trades are recorded as lost, which their owner is told. The
                # delivery's other parts are not delayed by it.
                self._give_up_part(owner_id, key, part.part_number)
                if _counts_towards_pause(error, delivery):
                    queue.record_counted_failure(
                        key.notifier_id, try_round=try_round, now=int(self._clock()),
                    )
                return
            # The part has few sends left: the next one comes late enough for
            # a destination that does not answer to work again.
            min_delay_s = unanswered_send_delay_s(unanswered_send_count)
        self._record_failure(
            queue, owner_id, delivery, error, try_round, min_delay_s=min_delay_s,
        )

    def _record_failure(
        self,
        queue: OwnedTradeQueue,
        owner_id: OwnerId,
        delivery: WaitingDelivery,
        error: QueuedSendError,
        try_round: int,
        *,
        min_delay_s: int = 0,
    ) -> None:
        """Record a failed attempt and when the next one comes.

        *min_delay_s*: the next attempt comes no sooner than this, whatever
        the schedule says.
        """
        key = delivery.key
        now = int(self._clock())
        hold_cause: HoldCause | None = None if error.cause == "trade" else error.cause
        if error.cause != "server":
            # A server failure is not the delivery's.
            try:
                if error.code_error is not None:
                    # First: a console that sees the failure then also finds its error.
                    queue.record_code_error(
                        key.notifier_id, error.code_error, try_round=try_round, now=now,
                    )
                queue.record_failure(
                    key, error=error.reason, owner_detail=error.owner_detail,
                    next_attempt_at=(
                        now + max(retry_delay_s(delivery.failure_count + 1), min_delay_s)
                        if hold_cause is None else None
                    ),
                    try_round=try_round, now=now,
                )
            except StoredValueError as exc:
                log.error(
                    "Delivery %s: the failure could not be stored (%s)",
                    key.delivery_id, type(exc).__name__,
                )
        recorded = queue.record_notifier_failure(
            key.notifier_id, hold_cause=hold_cause, try_round=try_round, now=now,
            is_reported=error.is_reported, min_hold_s=min_delay_s,
            counts_towards_pause=_counts_towards_pause(error, delivery),
        )
        # The reason only: the error's own text can quote the destination,
        # the user's code or a trade.
        log.warning(
            "Delivery %s: notifier %s did not write a part (%s, %s, %s)",
            key.delivery_id, key.notifier_id, error.reason, error.outcome, error.cause,
        )
        if error.is_reported:
            # Whoever can fix it was told by the notifier itself.
            return
        if error.cause == "server":
            tell_host_of_server_failure(key.notifier_id, error.reason)
        elif recorded is not None and recorded.is_first_failure:
            subject, body = first_failure_email(
                delivery.notifier_name, key.notifier_id, holds_all=hold_cause is not None,
                pause_after_days=pause_after_days(delivery.keep_unsent_days),
            )
            send_owner_email_if_due(
                queue, owner_id, notifier_id=key.notifier_id, kind="first_failure",
                interval_s=FIRST_FAILURE_EMAIL_INTERVAL_S, subject=subject, body=body, now=now,
            )

    def _commit_until_done(
        self, owner_id: OwnerId, commit: Callable[[OwnedTradeQueue], _ResultT],
    ) -> _ResultT:
        """Run *commit* again and again until it succeeds.

        First on the connection of the turn, then on a new one each time. What
        it records has already happened outside the relay. The owner stays
        claimed meanwhile, so nothing else is sent for them.
        """
        is_first_try = True
        while True:
            try:
                with connect() if is_first_try else contextlib.closing(init_db()) as conn:
                    return commit(OwnedTradeQueue(conn, owner_id))
            except (sqlite3.Error, OSError, SchemaVersionError) as exc:
                log.error(
                    "Trade queue: the outcome of a send could not be committed (%s) — "
                    "trying again in %g s",
                    type(exc).__name__, self._commit_retry_delay_s,
                )
                is_first_try = False
                time.sleep(self._commit_retry_delay_s)


def _counts_towards_pause(error: QueuedSendError, delivery: WaitingDelivery) -> bool:
    """Whether a failure of *delivery* counts towards the pause of its notifier.

    Never for a delivery that goes to the debug inbox: its failure says nothing
    about the notifier's own destination, and no write there would end it.
    """
    return error.counts_towards_pause and not delivery.has_debug_override
