"""Shared helpers for the tests of the trade queue.

Named ``test_*`` so that it stays out of the Docker image like every other
test file: the queued notifier defined here cannot be reached in the
product. It holds no tests.
"""

import contextlib
import logging
import os
import sqlite3
import tempfile
import unittest
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from relay_core.deliveries.store import DeliveryKey, connect
from relay_core.deliveries.trade_queue.code_error import CodeErrorDetail
from relay_core.deliveries.trade_queue.notifier_lookup import (
    ReadNotifierSettings,
    StoredNotifier,
    StoredNotifierSettings,
)
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue, TradesToQueue
from relay_core.deliveries.trade_queue.upkeep import TradeQueueUpkeep
from relay_core.deliveries.trade_queue.worker import OwnerTurnLog, TradeQueueWorker
from relay_core.notifier.base_record import TradeQueueSettings
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.queued_notifier import (
    DEFAULT_KEEP_UNSENT_DAYS,
    MIN_DIRECT_WRITE_S,
    FailureCause,
    PartOutcome,
    QueuedNotifier,
    QueuedSendError,
    QueuedTrade,
    UnlimitedWritePlace,
    WritePlace,
)
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import BuySell, Trade

IBKR = RelayId("ibkr")
OTHER_RELAY = RelayId("3f9c2a7d")

OWNER = OwnerId("a" * 32)
OTHER_OWNER = OwnerId("b" * 32)

NOW = 1_800_000_000
DAY_S = 86400

# Values that must never show up in a log, an email or a number.
TRADE_SYMBOL = "ZZSYMBOL"
TRADE_PRICE = 31337.25
RAW_VALUE = "ZZ-RAW-ACCOUNT-VALUE"
OWNER_DETAIL = "ZZ-CODE-ERROR-TEXT at line 3"
ERROR_MESSAGE = "ZZ-ERROR-MESSAGE with https://example.com/zz-destination"
SECRET_TEXTS = (TRADE_SYMBOL, "31337", RAW_VALUE, "ZZ-CODE-ERROR-TEXT", "ZZ-ERROR-MESSAGE",
                "zz-destination")


def make_trade(number: int = 1, *, exec_ids: Sequence[str] | None = None) -> Trade:
    """A sell trade of order *number*, with values the tests look for in logs."""
    return Trade(
        source="flex", symbol=TRADE_SYMBOL, assetClass="equity", side=BuySell.SELL,
        volume=1.0, price=TRADE_PRICE, cost=TRADE_PRICE, fee=0.0, orderId=f"ORD{number}",
        timestamp="2025-04-03T10:00:00", execIds=list(exec_ids or [f"TX{number}"]), fillCount=1,
        raw={"account": RAW_VALUE},
    )


def make_trades(count: int, *, first: int = 1) -> list[Trade]:
    return [make_trade(number) for number in range(first, first + count)]


def make_payload(
    *trades: Trade, errors: Sequence[str] = (), relay_id: RelayId = IBKR,
) -> WebhookPayloadTrades:
    return WebhookPayloadTrades(
        broker="ibkr", relayId=relay_id, data=list(trades), errors=list(errors),
    )


def send_failure(
    outcome: PartOutcome = "refused", cause: FailureCause = "trade", *, reason: str = "HTTP 503",
    counts_towards_pause: bool = False, code_error: CodeErrorDetail | None = None,
) -> QueuedSendError:
    """A failure as a notifier raises it, with texts that must stay out of the logs."""
    return QueuedSendError(
        ERROR_MESSAGE, reason=reason, outcome=outcome, cause=cause, owner_detail=OWNER_DETAIL,
        counts_towards_pause=counts_towards_pause, code_error=code_error,
    )


def order_ids(trades: Sequence[QueuedTrade]) -> list[str]:
    return [queued.trade.orderId for queued in trades]


class FakeClock:
    """A clock the tests move."""

    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingQueuedNotifier(QueuedNotifier[list[QueuedTrade]]):
    """A queued notifier for the tests: it records what it is asked, and fails on demand.

    Each list of errors is used up one per call; a call without an error
    left succeeds. ``before_write`` runs inside ``write_part``, before the
    part counts as written. Direct sends, which have a time limit, are
    recorded apart from the parts of the queue.
    """

    name = "recording"

    def __init__(
        self,
        notifier_id: str = "q1",
        *,
        owner_id: OwnerId = OWNER,
        keep_unsent_days: int = DEFAULT_KEEP_UNSENT_DAYS,
        saves_last_code_error: bool = True,
        prepare_errors: Sequence[Exception] = (),
        write_errors: Sequence[Exception] = (),
        direct_errors: Sequence[Exception] = (),
        before_write: Callable[[list[QueuedTrade]], None] | None = None,
    ) -> None:
        super().__init__(
            keep_unsent_days=keep_unsent_days, saves_last_code_error=saves_last_code_error,
            instance_label=notifier_id,
            display_name=f"Notifier {notifier_id}", owner_id=owner_id,
        )
        self.prepare_errors = list(prepare_errors)
        self.write_errors = list(write_errors)
        self.direct_errors = list(direct_errors)
        self.before_write = before_write
        self.prepared: list[list[str]] = []
        # The order ids of every part that was written, in order.
        self.written: list[list[str]] = []
        self.write_attempts: list[list[str]] = []
        self.sent_directly: list[list[str]] = []
        self.direct_limits_s: list[float] = []
        # Parts that were prepared and not released yet.
        self.held_part_count = 0
        self.tests: list[str] = []
        # Used up one per place that is asked for.
        self.place_errors: list[Exception] = []
        self.place_request_count = 0
        self.are_rows_counted = True

    @property
    def destination(self) -> str:
        return "the tests"

    @property
    def written_order_ids(self) -> list[str]:
        return [order_id for part in self.written for order_id in part]

    @property
    def counts_rows(self) -> bool:
        return self.are_rows_counted

    def take_write_place(self) -> WritePlace:
        self.place_request_count += 1
        if self.place_errors:
            raise self.place_errors.pop(0)
        return UnlimitedWritePlace()

    def prepare_part(
        self, trades: Sequence[QueuedTrade], *, place: WritePlace, limit_s: float | None = None,
    ) -> list[QueuedTrade]:
        if limit_s is None:
            self.prepared.append(order_ids(trades))
        else:
            # What the direct send has left in all.
            self.direct_limits_s.append(limit_s + MIN_DIRECT_WRITE_S)
        if self.prepare_errors:
            raise self.prepare_errors.pop(0)
        self.held_part_count += 1
        return list(trades)

    def write_part(self, prepared: list[QueuedTrade], *, limit_s: float | None = None) -> None:
        if limit_s is None:
            self.write_attempts.append(order_ids(prepared))
            errors, written = self.write_errors, self.written
        else:
            errors, written = self.direct_errors, self.sent_directly
        if self.before_write is not None:
            self.before_write(prepared)
        if errors:
            raise errors.pop(0)
        written.append(order_ids(prepared))

    def release_part(self, prepared: list[QueuedTrade]) -> None:
        self.held_part_count -= 1

    def write_test(self, text: str) -> None:
        if self.write_errors:
            raise self.write_errors.pop(0)
        self.tests.append(text)


class StoredNotifiers:
    """What the tests give the worker and the upkeep in place of the console db."""

    def __init__(self) -> None:
        self._stored: dict[tuple[OwnerId, str], StoredNotifier] = {}
        self._turned_on_at: dict[tuple[OwnerId, str], str | None] = {}
        self.load_error: Exception | None = None

    def save(
        self,
        notifier: RecordingQueuedNotifier,
        *,
        is_enabled: bool = True,
        relay_ids: tuple[RelayId, ...] | None = None,
        turned_on_at: str | None = None,
    ) -> RecordingQueuedNotifier:
        if notifier.owner_id is None:
            raise ValueError("A stored notifier has an owner")
        key = (notifier.owner_id, notifier.instance_label)
        self._stored[key] = StoredNotifier(
            notifier=notifier, is_enabled=is_enabled, relay_ids=relay_ids,
        )
        self._turned_on_at[key] = turned_on_at
        return notifier

    def delete(self, notifier: RecordingQueuedNotifier) -> None:
        if notifier.owner_id is None:
            raise ValueError("A stored notifier has an owner")
        del self._stored[(notifier.owner_id, notifier.instance_label)]

    def __call__(self, owner_id: OwnerId, notifier_id: str) -> StoredNotifier | None:
        if self.load_error is not None:
            raise self.load_error
        return self._stored.get((owner_id, notifier_id))

    def read_settings(self, owner_id: OwnerId, notifier_id: str) -> StoredNotifierSettings | None:
        """What the upkeep reads of a stored notifier: the settings its record would have."""
        stored = self(owner_id, notifier_id)
        if stored is None:
            return None
        notifier = stored.notifier
        return StoredNotifierSettings(
            trade_queue_settings=TradeQueueSettings(
                keep_unsent_days=notifier.keep_unsent_days,
                saves_last_code_error=notifier.saves_last_code_error,
            ) if isinstance(notifier, QueuedNotifier) else None,
            turned_on_at=self._turned_on_at.get((owner_id, notifier_id)),
        )

    @contextlib.contextmanager
    def open_settings(self) -> Iterator[ReadNotifierSettings]:
        yield self.read_settings


@dataclass(frozen=True, slots=True)
class DatabaseWork:
    """What ``record_database_work`` saw."""

    # The name of the file of each connection that was opened, in order.
    opened_files: list[str] = field(default_factory=list)
    # Every statement that ran on those connections, in order.
    statements: list[str] = field(default_factory=list)

    def count_opened(self, file_name: str) -> int:
        return self.opened_files.count(file_name)

    def find_statements(self, text: str) -> list[str]:
        """The statements that contain *text*."""
        return [statement for statement in self.statements if text in statement]

    @property
    def write_transaction_count(self) -> int:
        return len(self.find_statements("BEGIN IMMEDIATE"))


@contextlib.contextmanager
def record_database_work() -> Iterator[DatabaseWork]:
    """Record every SQLite connection opened meanwhile, and every statement run on them.

    In any thread. For the tests of what runs again and again with nothing to do.
    """
    work = DatabaseWork()
    real_connect = sqlite3.connect

    def connect_and_record(database: Any, *args: Any, **options: Any) -> sqlite3.Connection:
        conn: sqlite3.Connection = real_connect(database, *args, **options)
        work.opened_files.append(Path(str(database)).name)
        conn.set_trace_callback(work.statements.append)
        return conn

    with patch("sqlite3.connect", connect_and_record):
        yield work


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


class QueueTestCase(unittest.TestCase):
    """A deliveries db in a temporary directory, a clock, and no real email.

    Every log line of the test is captured (``self.log_lines``), tracebacks
    included, and every email that would be sent (``self.emails``).
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        self.db_path = str(self.tmp_dir / "deliveries.sqlite")
        env_patcher = patch.dict(os.environ, {
            "DELIVERIES_DB_PATH": self.db_path,
            "CONSOLE_DB_PATH": str(self.tmp_dir / "console.sqlite"),
        })
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop("DEBUG_WEBHOOK_PATH", None)

        self.clock = FakeClock()
        self.stored = StoredNotifiers()

        self.send_alert = MagicMock(return_value="sent")
        for target in (
            "relay_core.deliveries.trade_queue.alerts.send_alert",
            "relay_core.notifier.send_alert",
        ):
            patcher = patch(target, self.send_alert)
            patcher.start()
            self.addCleanup(patcher.stop)
        admin_patcher = patch(
            "relay_core.deliveries.trade_queue.alerts._is_admin",
            side_effect=lambda owner_id: owner_id == OWNER,
        )
        admin_patcher.start()
        self.addCleanup(admin_patcher.stop)

        self._log_capture = _LogCapture()
        self._log_capture.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        root = logging.getLogger()
        previous_level = root.level
        root.addHandler(self._log_capture)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, previous_level)
        self.addCleanup(root.removeHandler, self._log_capture)

    # ── What was said ────────────────────────────────────────────────

    @property
    def log_lines(self) -> list[str]:
        return self._log_capture.lines

    @property
    def emails(self) -> list[tuple[str, str]]:
        """``(subject, body)`` of every email, in order."""
        return [
            (call.kwargs["subject"], call.kwargs["body"])
            for call in self.send_alert.call_args_list
        ]

    def email_subjects(self) -> list[str]:
        return [subject for subject, _ in self.emails]

    def assert_nothing_of_a_trade_was_said(self) -> None:
        """No trade value, code error or error text in a log line or an email."""
        said = self.log_lines + [text for email in self.emails for text in email]
        for text in said:
            for secret in SECRET_TEXTS:
                self.assertNotIn(secret, text)

    # ── The worker and the upkeep ────────────────────────────────────

    def make_worker(self, **options: float) -> TradeQueueWorker:
        return TradeQueueWorker(
            load_notifier=self.stored, clock=self.clock,
            commit_retry_delay_s=options.get("commit_retry_delay_s", 0.0),
            look_interval_s=options.get("look_interval_s", 0.02),
            thread_count=int(options.get("thread_count", 4)),
        )

    def make_upkeep(self, turn_log: OwnerTurnLog | None = None) -> TradeQueueUpkeep:
        return TradeQueueUpkeep(
            turn_log or OwnerTurnLog(self.clock),
            open_notifier_settings=self.stored.open_settings, clock=self.clock,
        )

    def work_until_idle(self, worker: TradeQueueWorker, *, max_turns: int = 2000) -> int:
        """Give turns until nothing is due. Returns how many turns were given."""
        for turn in range(max_turns):
            if not worker.work_once():
                return turn
        raise AssertionError(f"The worker was still busy after {max_turns} turns")

    # ── The rows ─────────────────────────────────────────────────────

    def queue(
        self,
        notifier: RecordingQueuedNotifier,
        trades: Sequence[Trade],
        *,
        delivery_id: str = "d1",
        relay_id: RelayId = IBKR,
        replay_id: str = "",
        has_debug_override: bool = False,
    ) -> DeliveryKey:
        """Store *trades* for *notifier* as ``notify()`` does. Returns the delivery's key."""
        if notifier.owner_id is None:
            raise ValueError("A queued notifier has an owner")
        key = DeliveryKey(
            relay_id=relay_id, delivery_id=delivery_id,
            notifier_id=notifier.instance_label, replay_id=replay_id,
        )
        now = int(self.clock())
        with connect() as conn:
            OwnedTradeQueue(conn, notifier.owner_id).queue_trades([TradesToQueue(
                key=key, notifier_name=notifier.display_name, broker="ibkr", trades=trades,
                keep_until=now + notifier.keep_unsent_days * DAY_S,
                has_debug_override=has_debug_override,
            )], now=now)
        return key

    def delivery(self, key: DeliveryKey, owner_id: OwnerId = OWNER) -> dict[str, object]:
        """The delivery row of *key*, as a dict."""
        with connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM deliveries WHERE owner_id = ? AND relay_id = ?"
                " AND delivery_id = ? AND notifier_id = ? AND replay_id = ?",
                (owner_id, key.relay_id, key.delivery_id, key.notifier_id, key.replay_id),
            ).fetchone()
        if row is None:
            raise AssertionError(f"No delivery row for {key}")
        return dict(row)

    def parts(self, key: DeliveryKey, owner_id: OwnerId = OWNER) -> list[dict[str, object]]:
        """The part rows that are left of *key*, in order."""
        with connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM trade_queue_parts WHERE owner_id = ? AND relay_id = ?"
                " AND delivery_id = ? AND notifier_id = ? AND replay_id = ?"
                " ORDER BY part_number",
                (owner_id, key.relay_id, key.delivery_id, key.notifier_id, key.replay_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def count_rows(self, table: str, owner_id: OwnerId | None = None) -> int:
        with connect() as conn:
            if owner_id is None:
                (count,) = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            else:
                (count,) = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE owner_id = ?", (owner_id,),
                ).fetchone()
        return int(count)

    def execute(self, sql: str, values: Sequence[object] = ()) -> None:
        """Change the deliveries db directly, as a test that sets up a state does."""
        with connect() as conn:
            conn.execute(sql, tuple(values))
            conn.commit()
