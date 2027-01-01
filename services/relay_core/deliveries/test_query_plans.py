"""How SQLite finds the rows of the statements that run again and again.

``deliveries`` grows with every trade, and an open console and the trade
queue's worker keep reading it. Each plan here visits the rows that it
answers about, whatever else the table holds. The plan depends on the
schema only: nothing runs ``ANALYZE``.
"""

import sqlite3
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

from relay_core.deliveries.store import OwnedDeliveries, connect
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.owner_id import OwnerId

_OWNER = OwnerId("a" * 32)
_NOW = 1_800_000_000

_OF_NOTIFIER = "(owner_id=? AND notifier_id=?)"


def _find_plans(conn: sqlite3.Connection, call: Callable[[], object]) -> list[str]:
    """Run *call*, and return the plan of each statement it ran, in order."""
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        call()
    finally:
        conn.set_trace_callback(None)
    return [
        " / ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {statement}"))
        for statement in statements
    ]


class TestPlans(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        context = connect(str(Path(tmp.name) / "deliveries.sqlite"))
        self.conn = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def _store_delivered_row(self) -> None:
        """So that the statements that are only asked about a notifier with rows are asked."""
        self.conn.execute(
            "INSERT INTO deliveries (owner_id, relay_id, delivery_id, notifier_id, notifier_name,"
            " state, attempts, retry_count, is_resent_by_engine, has_debug_override, created_at,"
            " updated_at) VALUES (?, 'ibkr', 'd1', 'n1', 'N', 'delivered', 1, 0, 0, 0, ?, ?)",
            (_OWNER, _NOW, _NOW),
        )
        self.conn.commit()

    def test_summary_of_the_deliveries(self) -> None:
        self._store_delivered_row()
        deliveries = OwnedDeliveries(self.conn, _OWNER)
        plans = _find_plans(
            self.conn, lambda: deliveries.count_deliveries_by_notifier(["n1"], _NOW),
        )
        self.assertEqual(plans, [
            # The retrying rows, then the waiting ones, once for every notifier.
            "SEARCH deliveries USING INDEX deliveries_by_state (state=?)"
            " / USE TEMP B-TREE FOR GROUP BY",
            "SEARCH deliveries USING INDEX deliveries_waiting (owner_id=?)",
            # For each notifier: whether it has a row, its last outcome, its last day.
            "SCAN CONSTANT ROW / SCALAR SUBQUERY 1"
            f" / SEARCH deliveries USING COVERING INDEX deliveries_by_notifier {_OF_NOTIFIER}",
            f"SEARCH deliveries USING INDEX deliveries_sent_by_notifier {_OF_NOTIFIER}",
            "SEARCH deliveries USING INDEX deliveries_by_notifier"
            " (owner_id=? AND notifier_id=? AND updated_at>?)",
        ])

    def test_last_problem_of_a_delivery(self) -> None:
        queue = OwnedTradeQueue(self.conn, _OWNER)
        plans = _find_plans(self.conn, lambda: queue.find_last_delivery_problem("n1"))
        self.assertEqual(plans, [
            # Sorts the rows that wait, and no other.
            f"SEARCH deliveries USING INDEX deliveries_waiting {_OF_NOTIFIER}"
            " / USE TEMP B-TREE FOR ORDER BY",
            f"SEARCH deliveries USING INDEX deliveries_sent_by_notifier {_OF_NOTIFIER}",
        ])

    def test_due_deliveries_come_from_the_index_in_their_order(self) -> None:
        queue = OwnedTradeQueue(self.conn, _OWNER)
        plans = _find_plans(
            self.conn, lambda: queue.list_due_deliveries("n1", now=_NOW, limit=200),
        )
        self.assertEqual(
            plans, [f"SEARCH deliveries USING INDEX deliveries_waiting {_OF_NOTIFIER}"],
        )
