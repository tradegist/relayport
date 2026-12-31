"""The trade queue across a process that is killed at each step and started again.

Each test runs the step in a child process that kills itself (SIGKILL, as
Docker does to a relay that does not stop) at a chosen point, then does what
a new start does and checks the result: a trade lost, written twice, or
neither. The destination is a file the child appends to, one line per part.

Run as a script, this module is that child.
"""

import os
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from relay_core.deliveries.store import DeliveryKey, connect
from relay_core.deliveries.trade_queue.all_owners import expire_deliveries_of_all_owners
from relay_core.deliveries.trade_queue.limits import SENDING_GRACE_S
from relay_core.deliveries.trade_queue.notifier_lookup import StoredNotifier
from relay_core.deliveries.trade_queue.store import NO_ANSWER_ERROR, OwnedTradeQueue, TradesToQueue
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    IBKR,
    NOW,
    OWNER,
    QueueTestCase,
    make_trades,
)
from relay_core.deliveries.trade_queue.worker import TradeQueueWorker
from relay_core.encryption import loaded_key
from relay_core.encryption.test_support import TEST_KEY
from relay_core.notifier.queued_notifier import QueuedNotifier, QueuedTrade, WritePlace
from relay_core.owner_id import OwnerId

_KEY = DeliveryKey(relay_id=IBKR, delivery_id="d1", notifier_id="q1")
_TRADE_COUNT = 30
_FIRST_PART = ",".join(f"ORD{number}" for number in range(1, 26))
_SECOND_PART = ",".join(f"ORD{number}" for number in range(26, 31))


def _kill_this_process() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


class _FileNotifier(QueuedNotifier[list[QueuedTrade]]):
    """Appends one line per part to a file, and kills the process where told."""

    name = "file"

    def __init__(self, destination: Path, kill_at: str) -> None:
        super().__init__(instance_label="q1", display_name="File", owner_id=OWNER)
        self._destination = destination
        self._kill_at = kill_at
        self._prepared_count = 0

    @property
    def destination(self) -> str:
        return "a file of the tests"

    def prepare_part(
        self, trades: Sequence[QueuedTrade], *, place: WritePlace, limit_s: float | None = None,
    ) -> list[QueuedTrade]:
        self._prepared_count += 1
        if self._kill_at == "while_preparing":
            _kill_this_process()
        if self._kill_at == "after_the_first_part_is_recorded" and self._prepared_count == 2:
            _kill_this_process()
        return list(trades)

    def write_part(self, prepared: list[QueuedTrade], *, limit_s: float | None = None) -> None:
        if self._kill_at == "before_the_request_leaves":
            _kill_this_process()
        with self._destination.open("a") as file:
            file.write(",".join(queued.trade.orderId for queued in prepared) + "\n")
            file.flush()
            os.fsync(file.fileno())
        if self._kill_at == "after_the_destination_wrote":
            _kill_this_process()

    def write_test(self, text: str) -> None:
        raise NotImplementedError


def _queue_trades(conn: sqlite3.Connection, trade_count: int = _TRADE_COUNT) -> None:
    OwnedTradeQueue(conn, OWNER).queue_trades([TradesToQueue(
        key=_KEY, notifier_name="File", broker="ibkr", trades=make_trades(trade_count),
        keep_until=NOW + 7 * DAY_S, has_debug_override=False,
    )], now=NOW)


def _run_child(directory: Path, action: str, kill_at: str) -> None:
    """What the child process does. The parent set the paths in its environment."""
    loaded_key.set_loaded_key(TEST_KEY)
    if action == "queue":
        with connect() as conn:
            if kill_at == "before_the_commit":
                # Inside the transaction, after every row was inserted.
                conn.set_trace_callback(
                    lambda sql: _kill_this_process() if sql.startswith("COMMIT") else None,
                )
            _queue_trades(conn)
            if kill_at == "after_the_commit":
                _kill_this_process()
    elif action == "work":
        notifier = _FileNotifier(directory / "destination.log", kill_at)

        def load(owner_id: OwnerId, notifier_id: str) -> StoredNotifier | None:
            return StoredNotifier(notifier=notifier, is_enabled=True, relay_ids=None)

        worker = TradeQueueWorker(load_notifier=load, clock=lambda: NOW + 10)
        while worker.work_once():
            pass
    elif action == "expire":
        with connect() as conn:
            conn.set_trace_callback(
                lambda sql: _kill_this_process() if sql.startswith("DELETE") else None,
            )
            expire_deliveries_of_all_owners(
                conn, now=NOW + 7 * DAY_S, sending_grace_s=SENDING_GRACE_S,
            )
    else:
        raise SystemExit(f"Unknown action {action!r}")


class _CrashTestCase(QueueTestCase):
    def _child(self, action: str, kill_at: str = "nowhere") -> int:
        """Run one step in a child process. Returns its exit code: -9 when it killed itself."""
        services_dir = Path(__file__).resolve().parents[3]
        result = subprocess.run(
            [sys.executable, "-m", __spec__.name, str(self.tmp_dir), action, kill_at],
            cwd=services_dir, env={**os.environ, "PYTHONPATH": str(services_dir)},
            capture_output=True, text=True, timeout=60, check=False,
        )
        if result.returncode not in (0, -signal.SIGKILL):
            raise AssertionError(f"The child failed:\n{result.stderr}")
        return result.returncode

    def _killed(self, action: str, kill_at: str) -> None:
        self.assertEqual(self._child(action, kill_at), -signal.SIGKILL, kill_at)

    def _written_parts(self) -> list[str]:
        destination = self.tmp_dir / "destination.log"
        return destination.read_text().splitlines() if destination.exists() else []

    def _work_after_restart(self) -> None:
        self.assertEqual(self._child("work"), 0)


class TestKilledWhileQueueing(_CrashTestCase):
    def test_before_the_commit_nothing_is_stored_and_the_resend_queues_once(self) -> None:
        self._killed("queue", "before_the_commit")
        for table in ("deliveries", "trade_queue_parts", "trade_queue_seen_trades"):
            self.assertEqual(self.count_rows(table), 0, table)
        # The fills were not marked: the engine sends them again.
        self.assertEqual(self._child("queue"), 0)
        self._work_after_restart()
        self.assertEqual(self._written_parts(), [_FIRST_PART, _SECOND_PART])

    def test_after_the_commit_the_resend_queues_nothing_more(self) -> None:
        self._killed("queue", "after_the_commit")
        self.assertEqual(self._child("queue"), 0)
        self.assertEqual(self.count_rows("deliveries"), 1)
        self.assertEqual(self.count_rows("trade_queue_parts"), 2)
        self._work_after_restart()
        self.assertEqual(self._written_parts(), [_FIRST_PART, _SECOND_PART])
        self.assertEqual(self.delivery(_KEY)["state"], "delivered")


class TestKilledWhileWriting(_CrashTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(self._child("queue"), 0)

    def test_while_the_code_runs_neither_lost_nor_twice(self) -> None:
        self._killed("work", "while_preparing")
        self.assertEqual(self.parts(_KEY)[0]["unanswered_send_count"], 0)
        self._work_after_restart()
        self.assertEqual(self._written_parts(), [_FIRST_PART, _SECOND_PART])

    def test_after_about_to_send_and_before_the_request_leaves(self) -> None:
        self._killed("work", "before_the_request_leaves")
        part = self.parts(_KEY)[0]
        self.assertEqual(part["unanswered_send_count"], 1)
        self.assertIsNotNone(part["sending_since"])
        self._work_after_restart()
        self.assertEqual(self._written_parts(), [_FIRST_PART, _SECOND_PART])
        row = self.delivery(_KEY)
        self.assertEqual((row["state"], row["lost_trade_count"]), ("delivered", 0))

    def test_between_the_write_and_the_commit_of_its_progress_it_is_written_twice(self) -> None:
        self._killed("work", "after_the_destination_wrote")
        self.assertEqual(self._written_parts(), [_FIRST_PART])
        row = self.delivery(_KEY)
        self.assertEqual((row["state"], row["written_trade_count"]), ("waiting", 0))
        self._work_after_restart()
        self.assertEqual(self._written_parts(), [_FIRST_PART, _FIRST_PART, _SECOND_PART])
        self.assertEqual(self.delivery(_KEY)["state"], "delivered")

    def test_never_more_than_three_times(self) -> None:
        for _ in range(3):
            self._killed("work", "after_the_destination_wrote")
        self.assertEqual(self._written_parts(), [_FIRST_PART] * 3)
        # A fourth kill at the same place finds nothing to send of that part.
        self.assertEqual(self._child("work", "after_the_destination_wrote"), -signal.SIGKILL)
        self.assertEqual(self._written_parts(), [_FIRST_PART] * 3 + [_SECOND_PART])
        self._work_after_restart()
        row = self.delivery(_KEY)
        self.assertEqual(
            (row["state"], row["written_trade_count"], row["lost_trade_count"]),
            ("failed", 5, 25),
        )
        self.assertEqual(row["last_error"], NO_ANSWER_ERROR)
        self.assertEqual(self._written_parts().count(_SECOND_PART), 2)

    def test_three_kills_before_the_request_leaves_give_the_part_up_unwritten(self) -> None:
        """Nobody can tell these from sends that got no answer: recorded as lost, not twice."""
        for _ in range(3):
            self._killed("work", "before_the_request_leaves")
        self._work_after_restart()
        self.assertEqual(self._written_parts(), [_SECOND_PART])
        row = self.delivery(_KEY)
        self.assertEqual((row["state"], row["lost_trade_count"], row["is_loss_reported"]), (
            "failed", 25, 0,
        ))

    def test_after_the_progress_is_recorded_neither_lost_nor_twice(self) -> None:
        self._killed("work", "after_the_first_part_is_recorded")
        self.assertEqual(self.delivery(_KEY)["written_trade_count"], 25)
        self._work_after_restart()
        self.assertEqual(self._written_parts(), [_FIRST_PART, _SECOND_PART])


class TestKilledWhileExpiring(_CrashTestCase):
    def test_delivery_is_either_whole_or_ended_and_the_next_pass_ends_it(self) -> None:
        self.assertEqual(self._child("queue"), 0)
        self._killed("expire", "inside_the_transaction")
        row = self.delivery(_KEY)
        self.assertEqual((row["state"], row["lost_trade_count"]), ("waiting", 0))
        self.assertEqual(len(self.parts(_KEY)), 2)
        with connect() as conn:
            self.assertEqual(expire_deliveries_of_all_owners(
                conn, now=NOW + 7 * DAY_S, sending_grace_s=SENDING_GRACE_S,
            ), 1)
        row = self.delivery(_KEY)
        self.assertEqual((row["state"], row["lost_trade_count"]), ("failed", _TRADE_COUNT))
        self.assertEqual(self.parts(_KEY), [])


if __name__ == "__main__":
    _run_child(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
