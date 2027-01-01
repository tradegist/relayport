"""What ``GET /notifiers`` answers about a notifier's deliveries, for every state they can be in.

One notifier per case, all in one list: an open console keeps asking for it,
so its statements are written to visit few rows, and each of them has to give
the same answer whatever else the table holds.
"""

import time
from collections.abc import Sequence
from typing import Any

from relay_core.console.api import to_iso
from relay_core.console.test_support import NOTIFIERS_PATH, ConsoleTestCase
from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.deliveries.store import (
    RECENT_NOT_DELIVERED_WINDOW_S,
    DeliveryKey,
    OwnedDeliveries,
    SentDeliveryState,
)
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue, TradesToQueue
from relay_core.deliveries.trade_queue.test_support import make_trade
from relay_core.notifier.google_sheet.test_support import make_record
from relay_core.notifier.records import row_from_record
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

_IBKR = RelayId("ibkr")
_DAY_S = 86400


class TestListOfEveryState(ConsoleTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.now = int(time.time())
        self._delivery_count = 0
        self.expected: dict[str, tuple[Any, Any, int]] = {}

    def _next_key(self, notifier_id: str) -> DeliveryKey:
        self._delivery_count += 1
        return DeliveryKey(
            relay_id=_IBKR, delivery_id=f"d{self._delivery_count}", notifier_id=notifier_id,
        )

    def _send(
        self, notifier_id: str, state: SentDeliveryState, *, age_s: int,
        is_resent_by_engine: bool = False, owner_id: OwnerId | None = None,
    ) -> None:
        """A delivery sent in the dispatch itself."""
        is_retrying = state == "retrying"
        now = self.now - age_s
        with connect_deliveries_db() as conn:
            OwnedDeliveries(conn, owner_id or self.admin_owner_id).record_send_outcome(
                self._next_key(notifier_id), notifier_name="Sheet", state=state, attempts=1,
                error=None if state == "delivered" else f"HTTP 500 at {age_s}", now=now,
                payload_json="{}" if is_retrying else None,
                next_attempt_at=now + 60 if is_retrying else None,
                is_resent_by_engine=is_resent_by_engine,
            )

    def _skip(self, notifier_id: str, *, age_s: int) -> None:
        with connect_deliveries_db() as conn:
            OwnedDeliveries(conn, self.admin_owner_id).record_skipped(
                self._next_key(notifier_id), notifier_name="Sheet", now=self.now - age_s,
            )

    def _queue(
        self, notifier_id: str, *, age_s: int, failed_ages_s: Sequence[int] = (),
        written_age_s: int | None = None, lost_age_s: int | None = None,
        owner_id: OwnerId | None = None,
    ) -> None:
        """A delivery of the trade queue, and what became of it."""
        key = self._next_key(notifier_id)
        with connect_deliveries_db() as conn:
            queue = OwnedTradeQueue(conn, owner_id or self.admin_owner_id)
            queue.queue_trades([TradesToQueue(
                key=key, notifier_name="Sheet", broker="ibkr",
                trades=[make_trade(self._delivery_count)], keep_until=self.now + 7 * _DAY_S,
                has_debug_override=False,
            )], now=self.now - age_s)
            for failed_age_s in failed_ages_s:
                queue.record_failure(
                    key, error="HTTP 500", owner_detail=f"Refused at {failed_age_s}",
                    next_attempt_at=self.now, try_round=0, now=self.now - failed_age_s,
                )
            if written_age_s is not None:
                queue.record_part_written(key, 0, now=self.now - written_age_s)
            if lost_age_s is not None:
                queue.end_delivery(
                    key, error="Its time is up", reports_loss=True, now=self.now - lost_age_s,
                )

    def _add(self, notifier_id: str, *, enabled: bool = True) -> None:
        record = make_record(notifier_id, owner_id=self.admin_owner_id, enabled=enabled)
        with connect(self.db_path) as conn:
            OwnedNotifiers(conn, self.admin_owner_id).insert_notifier(row_from_record(record))

    def _expect(
        self, notifier_id: str, last: tuple[str, int] | None, *, retrying: int = 0,
        not_delivered: int = 0, problem: tuple[str, int] | None = None, waiting: int = 0,
    ) -> None:
        """A notifier that has rows. The two times are ages in seconds."""
        self.expected[notifier_id] = (
            {
                "lastState": None if last is None else last[0],
                "lastAt": None if last is None else to_iso(self.now - last[1]),
                "retryingCount": retrying,
                "notDeliveredLast24hCount": not_delivered,
            },
            None if problem is None
            else {"message": problem[0], "at": to_iso(self.now - problem[1])},
            waiting,
        )

    def _store_every_case(self) -> None:
        self._add("without-rows")
        self.expected["without-rows"] = (None, None, 0)

        self._add("delivered")
        self._send("delivered", "failed", age_s=200)
        self._send("delivered", "delivered", age_s=100)
        self._expect("delivered", ("delivered", 100), not_delivered=1)

        self._add("failed-for-good")
        self._send("failed-for-good", "delivered", age_s=300)
        self._send("failed-for-good", "failed", age_s=RECENT_NOT_DELIVERED_WINDOW_S + 600)
        self._send("failed-for-good", "failed", age_s=90)
        self._expect(
            "failed-for-good", ("failed", 90), not_delivered=1, problem=("HTTP 500 at 90", 90),
        )

        self._add("resent-by-engine")
        self._send("resent-by-engine", "failed", age_s=80, is_resent_by_engine=True)
        self._expect("resent-by-engine", ("failed", 80), problem=("HTTP 500 at 80", 80))

        self._add("retrying")
        self._send("retrying", "failed", age_s=400)
        self._send("retrying", "retrying", age_s=70)
        self._send("retrying", "retrying", age_s=60)
        self._expect(
            "retrying", ("retrying", 60), retrying=2, not_delivered=1,
            problem=("HTTP 500 at 400", 400),
        )

        self._add("untried")
        self._queue("untried", age_s=50)
        self._expect("untried", None, waiting=1)

        self._add("untried-after-a-delivery")
        self._queue("untried-after-a-delivery", age_s=150, written_age_s=140)
        self._queue("untried-after-a-delivery", age_s=50)
        self._expect("untried-after-a-delivery", ("delivered", 140), waiting=1)

        self._add("waiting-that-failed")
        self._queue("waiting-that-failed", age_s=90, failed_ages_s=[80, 45])
        self._queue("waiting-that-failed", age_s=88, failed_ages_s=[70])
        self._queue("waiting-that-failed", age_s=20)
        self._expect(
            "waiting-that-failed", ("retrying", 45), retrying=2, problem=("Refused at 45", 45),
            waiting=3,
        )

        self._add("waiting-that-failed-before-a-delivery")
        self._queue("waiting-that-failed-before-a-delivery", age_s=90, failed_ages_s=[85])
        self._queue("waiting-that-failed-before-a-delivery", age_s=60, written_age_s=40)
        self._expect(
            "waiting-that-failed-before-a-delivery", ("delivered", 40), retrying=1,
            problem=("Refused at 85", 85), waiting=1,
        )

        self._add("lost")
        self._queue("lost", age_s=300, written_age_s=290)
        self._queue("lost", age_s=200, failed_ages_s=[150], lost_age_s=35)
        self._expect("lost", ("failed", 35), not_delivered=1, problem=("Its time is up", 35))

        self._add("paused", enabled=False)
        self._skip("paused", age_s=30)
        self._skip("paused", age_s=10)
        self._expect("paused", None)

        self._add("paused-after-a-failure", enabled=False)
        self._send("paused-after-a-failure", "delivered", age_s=500)
        self._send("paused-after-a-failure", "failed", age_s=400)
        self._queue("paused-after-a-failure", age_s=300)
        for age_s in (30, 20, 10):
            self._skip("paused-after-a-failure", age_s=age_s)
        self._expect(
            "paused-after-a-failure", ("failed", 400), not_delivered=1,
            problem=("HTTP 500 at 400", 400), waiting=1,
        )

        # Neither is the signed-in user's, or is a notifier any more.
        other_owner = OwnerId("f" * 32)
        for notifier_id in ("without-rows", "untried", "delivered"):
            self._send(notifier_id, "retrying", age_s=5, owner_id=other_owner)
            self._send(notifier_id, "failed", age_s=4, owner_id=other_owner)
            self._queue(notifier_id, age_s=3, failed_ages_s=[2], owner_id=other_owner)
        self._send("deleted-notifier", "failed", age_s=5)

    async def test_every_state_has_its_answer(self) -> None:
        self._store_every_case()
        resp = await self.client.get(NOTIFIERS_PATH, headers=await self._login())
        self.assertEqual(resp.status, 200, await resp.text())
        body = await resp.json()
        summaries = body["deliverySummaries"]
        answers = {
            notifier["id"]: (
                summaries.get(notifier["id"]), notifier["lastProblem"],
                notifier["waitingTradeCount"],
            )
            for notifier in body["notifiers"]
        }
        self.assertEqual(set(answers), set(self.expected))
        for notifier_id, expected in self.expected.items():
            with self.subTest(notifier=notifier_id):
                self.assertEqual(answers[notifier_id], expected)
        self.assertEqual(set(summaries), set(self.expected) - {"without-rows"})
