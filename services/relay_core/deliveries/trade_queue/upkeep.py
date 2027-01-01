"""What the trade queue does every minute, whatever its worker is doing.

A thread of its own, so that a trade is deleted when its time is up even
while every worker thread waits for a slow destination, its notifier is
paused, or its owner's turn has not come.

Each pass, in this order:

    1. Expiry. Plain SQL over the stored times: nothing is decrypted and no
       notifier is read, so it works when everything else fails.
    2. Each notifier that has trades waiting, or the last error of its code
       kept, is read as it is stored now, without being built, all of them on
       one connection to the console db. One that was deleted has its trades
       ended. The others get the number of days they keep trades applied to
       what already waits, and lose the error when their owner does not want it
       saved, or when it is from before they were last turned on, which heals a
       save that could not reach the deliveries db.
    3. Expiry again, for what step 2 made shorter.
    4. The emails to owners: trades that were not delivered, a queue that is
       nearly full.
    5. The alert to the host when due trades wait too long for their turn.
    6. The write-ahead file is emptied, so that deleted trades do not stay
       in it.

A step that fails is logged and the others still run.
"""

import logging
import sqlite3
import threading
import time
from collections.abc import Callable

from ..store import connect
from .alerts import (
    lost_trades_email,
    nearly_full_email,
    send_owner_email_if_due,
    tell_host_queue_is_late,
)
from .all_owners import (
    NotifierToCheck,
    expire_deliveries_of_all_owners,
    list_notifiers_to_check_of_all_owners,
    list_notifiers_with_unreported_losses_of_all_owners,
    read_queue_numbers_of_all_owners,
    truncate_write_ahead_file,
)
from .failing_notifiers.rules import to_epoch
from .limits import (
    LATE_AFTER_S,
    LOSS_EMAIL_INTERVAL_S,
    NEARLY_FULL_EMAIL_INTERVAL_S,
    NEARLY_FULL_WAITING_TRADES,
    SENDING_GRACE_S,
    UPKEEP_INTERVAL_S,
)
from .notifier_lookup import (
    OpenNotifierSettings,
    ReadNotifierSettings,
    open_stored_notifier_settings,
)
from .store import DELETED_NOTIFIER_ERROR, OwnedTradeQueue
from .worker import OwnerTurnLog

log = logging.getLogger("deliveries.trade_queue")


class TradeQueueUpkeep:
    """The minute pass, and the thread that repeats it."""

    def __init__(
        self,
        turn_log: OwnerTurnLog,
        *,
        open_notifier_settings: OpenNotifierSettings = open_stored_notifier_settings,
        clock: Callable[[], float] = time.time,
        interval_s: float = UPKEEP_INTERVAL_S,
    ) -> None:
        self._turn_log = turn_log
        self._open_notifier_settings = open_notifier_settings
        self._clock = clock
        self._interval_s = interval_s
        self._is_stopping = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the thread. Once per upkeep."""
        if self._thread is not None:
            raise RuntimeError("The trade queue's upkeep already runs")
        # Daemon: nothing it does needs to finish before the process ends.
        self._thread = threading.Thread(
            target=self._run_until_stopped, name="trade-queue-upkeep", daemon=True,
        )
        self._thread.start()

    def stop(self, wait_s: float) -> None:
        self._is_stopping.set()
        if self._thread is not None:
            self._thread.join(wait_s)

    def _run_until_stopped(self) -> None:
        while not self._is_stopping.is_set():
            self.run_once()
            self._is_stopping.wait(self._interval_s)

    def run_once(self) -> None:
        """Do one pass. Blocking (SQLite, the console db, emails). Never raises."""
        steps: list[tuple[str, Callable[[], None]]] = [
            ("expiry", self._expire),
            ("the check of the stored notifiers", self._apply_stored_notifiers),
            ("expiry", self._expire),
            ("the emails about lost trades", self._tell_owners_of_lost_trades),
            ("the emails about full queues", self._tell_owners_of_nearly_full_queues),
            ("the check for late trades", self._tell_host_when_late),
            ("emptying the write-ahead file", self._truncate_write_ahead_file),
        ]
        for name, step in steps:
            try:
                step()
            except Exception as exc:
                # The type only: a message can hold a path or a stored value.
                log.error("Trade queue upkeep: %s failed (%s)", name, type(exc).__name__)

    def _expire(self) -> None:
        with connect() as conn:
            ended_count = expire_deliveries_of_all_owners(
                conn, now=int(self._clock()), sending_grace_s=SENDING_GRACE_S,
            )
        if ended_count:
            log.warning(
                "Trade queue: %d waiting delivery(ies) were not written before their "
                "time was up — their trades are recorded as not delivered",
                ended_count,
            )

    def _apply_stored_notifiers(self) -> None:
        """Apply what each listed notifier's stored settings say. Builds no notifier.

        A notifier with nothing to change costs reads only: each write of the
        queue looks first, and takes the write lock when there is something to
        change.
        """
        now = int(self._clock())
        with connect() as conn:
            to_check_list = list_notifiers_to_check_of_all_owners(conn)
            if not to_check_list:
                return
            with self._open_notifier_settings() as read_settings:
                for to_check in to_check_list:
                    self._apply_stored_notifier(conn, read_settings, to_check, now)

    def _apply_stored_notifier(
        self,
        conn: sqlite3.Connection,
        read_settings: ReadNotifierSettings,
        to_check: NotifierToCheck,
        now: int,
    ) -> None:
        queue = OwnedTradeQueue(conn, to_check.owner_id)
        try:
            stored = read_settings(to_check.owner_id, to_check.notifier_id)
            if stored is None:
                queue.end_deliveries_of_notifier(
                    to_check.notifier_id, error=DELETED_NOTIFIER_ERROR,
                    reports_loss=False, now=now,
                )
                queue.forget_notifier(to_check.notifier_id)
            elif (settings := stored.trade_queue_settings) is not None:
                queue.apply_keep_unsent_days(to_check.notifier_id, settings.keep_unsent_days)
                if not settings.saves_last_code_error:
                    queue.forget_code_error(to_check.notifier_id)
                elif stored.turned_on_at is not None:
                    queue.forget_code_error_before(
                        to_check.notifier_id, to_epoch(stored.turned_on_at),
                    )
        except Exception as exc:
            # One notifier that cannot be read holds back no other.
            log.error(
                "Trade queue upkeep: notifier %s could not be checked (%s)",
                to_check.notifier_id, type(exc).__name__,
            )

    def _tell_owners_of_lost_trades(self) -> None:
        now = int(self._clock())
        with connect() as conn:
            for lossy in list_notifiers_with_unreported_losses_of_all_owners(conn):
                queue = OwnedTradeQueue(conn, lossy.owner_id)
                summary = queue.summarise_unreported_losses(lossy.notifier_id)
                if not summary.row_ids:
                    continue
                subject, body = lost_trades_email(lossy.notifier_name, lossy.notifier_id, summary)
                result = send_owner_email_if_due(
                    queue, lossy.owner_id, notifier_id=lossy.notifier_id,
                    kind="trades_not_delivered", interval_s=LOSS_EMAIL_INTERVAL_S,
                    subject=subject, body=body, now=now,
                )
                # An email that was not due or could not be sent leaves the
                # losses unreported: the next one covers them.
                if result in ("sent", "not_configured"):
                    queue.record_losses_reported(summary)

    def _tell_owners_of_nearly_full_queues(self) -> None:
        now = int(self._clock())
        with connect() as conn:
            for numbers in read_queue_numbers_of_all_owners(conn, now):
                if numbers.waiting_trade_count < NEARLY_FULL_WAITING_TRADES:
                    continue
                subject, body = nearly_full_email(numbers.waiting_trade_count)
                send_owner_email_if_due(
                    OwnedTradeQueue(conn, numbers.owner_id), numbers.owner_id,
                    notifier_id="", kind="nearly_full",
                    interval_s=NEARLY_FULL_EMAIL_INTERVAL_S,
                    subject=subject, body=body, now=now,
                )

    def find_late_waits_s(self) -> list[int]:
        """Return, for each owner with a late trade, how long it has waited for a turn.

        Counted from when the trade became due or from the owner's last turn
        that got an answer, whichever is later: a trade behind its own
        owner's backlog is not late while that owner is being served.
        """
        now = int(self._clock())
        with connect() as conn:
            numbers = read_queue_numbers_of_all_owners(conn, now)
        waits_s = [
            now - max(owner.oldest_due_at, self._turn_log.last_answer_at(owner.owner_id))
            for owner in numbers if owner.oldest_due_at is not None
        ]
        return [wait_s for wait_s in waits_s if wait_s >= LATE_AFTER_S]

    def _tell_host_when_late(self) -> None:
        late_waits_s = self.find_late_waits_s()
        if late_waits_s:
            log.error(
                "Trade queue is late: %d owner(s) have a due trade that waited up to %d s",
                len(late_waits_s), max(late_waits_s),
            )
            tell_host_queue_is_late(
                late_owner_count=len(late_waits_s), longest_wait_s=max(late_waits_s),
            )

    def _truncate_write_ahead_file(self) -> None:
        with connect() as conn:
            truncate_write_ahead_file(conn)
