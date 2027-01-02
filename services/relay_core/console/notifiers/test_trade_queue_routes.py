"""The console API's notifier endpoints with trades waiting in the trade queue.

These hold for any queued notifier, so the waiting rows are put there directly,
under the id of a webhook notifier, and a save is made with that notifier built
as a queued one.
"""

import contextlib
import sqlite3
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import PropertyMock, patch

from relay_core.console.notifiers.google_sheet_checks import (
    MAX_REQUESTED_TRIES_PER_MINUTE,
    MAX_SHEET_CHANGES_PER_MINUTE,
    enforce_change_limit,
)
from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.console.test_support import (
    CSRF_HEADERS,
    NOTIFIERS_PATH,
    USER_NAME,
    USER_PASSWORD,
    ConsoleTestCase,
)
from relay_core.deliveries.store import DeliveryKey
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.trade_queue.all_owners import expire_deliveries_of_all_owners
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue, TradesToQueue
from relay_core.deliveries.trade_queue.test_support import (
    RecordingQueuedNotifier,
    make_trades,
)
from relay_core.notifier.base_record import TradeQueueSettings
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

_IBKR = RelayId("ibkr")
_DAY_S = 86400


class _WaitingTradesTestCase(ConsoleTestCase):
    def _queue(
        self, owner_id: OwnerId, notifier_id: str, delivery_id: str = "d1", *, age_s: int = 60,
    ) -> DeliveryKey:
        key = DeliveryKey(relay_id=_IBKR, delivery_id=delivery_id, notifier_id=notifier_id)
        now = int(time.time()) - age_s
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, owner_id).queue_trades([TradesToQueue(
                key=key, notifier_name="Sheet", broker="ibkr",
                trades=make_trades(2, first=abs(hash(delivery_id)) % 10_000),
                keep_until=now + 7 * _DAY_S, has_debug_override=False,
            )], now=now)
        return key

    def _fail(self, owner_id: OwnerId, key: DeliveryKey, *, next_attempt_at: int) -> None:
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, owner_id).record_failure(
                key, error="HTTP 503", owner_detail="detail", next_attempt_at=next_attempt_at,
                try_round=0, now=int(time.time()) - 30,
            )

    def _row(self, owner_id: OwnerId, key: DeliveryKey) -> dict[str, Any]:
        with connect_deliveries_db() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM deliveries WHERE owner_id = ? AND delivery_id = ?"
                " AND notifier_id = ?", (owner_id, key.delivery_id, key.notifier_id),
            ).fetchone()
        return dict(row)

    def _part_count(self, owner_id: OwnerId) -> int:
        with connect_deliveries_db() as conn:
            (count,) = conn.execute(
                "SELECT COUNT(*) FROM trade_queue_parts WHERE owner_id = ?", (owner_id,),
            ).fetchone()
        return int(count)

    @contextlib.contextmanager
    def _built_as_a_queued_notifier(self, notifier_id: str) -> Iterator[None]:
        """Have the routes take the notifier for one that uses the trade queue.

        Both as they learn it: from the notifier a save builds, and from the
        stored record for what builds none. No worker runs here, so a requested
        try does not wait for its outcome.
        """
        with patch(
            "relay_core.console.notifiers.routes.build_notifier",
            return_value=RecordingQueuedNotifier(
                notifier_id, owner_id=self.admin_owner_id, keep_unsent_days=2,
            ),
        ), patch.object(
            WebhookRecord, "trade_queue_settings", new_callable=PropertyMock,
            return_value=TradeQueueSettings(keep_unsent_days=2, saves_last_code_error=True),
        ), patch("relay_core.console.notifiers.queue_status._TRY_OUTCOME_WAIT_S", 0.0):
            yield

    async def _summaries(self, auth: dict[str, str]) -> Any:
        resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 200, await resp.text())
        return (await resp.json())["deliverySummaries"]


class TestDeliverySummaryOfWaitingTrades(_WaitingTradesTestCase):
    async def test_list_loads_with_trades_waiting(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        self._queue(self.admin_owner_id, notifier_id)
        summary = (await self._summaries(auth))[notifier_id]
        self.assertEqual(summary, {
            "lastState": None, "lastAt": None, "retryingCount": 0, "notDeliveredLast24hCount": 0,
        })

    async def test_waiting_trade_that_failed_is_shown_as_being_retried(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        self._queue(self.admin_owner_id, notifier_id, "untried")
        failed = self._queue(self.admin_owner_id, notifier_id, "failed")
        self._fail(self.admin_owner_id, failed, next_attempt_at=int(time.time()) + 600)
        summary = (await self._summaries(auth))[notifier_id]
        self.assertEqual(
            (summary["lastState"], summary["retryingCount"], summary["notDeliveredLast24hCount"]),
            ("retrying", 1, 0),
        )
        self.assertIsNotNone(summary["lastAt"])

    async def test_trades_that_expired_count_as_not_delivered(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        self._queue(self.admin_owner_id, notifier_id, age_s=8 * _DAY_S)
        with connect_deliveries_db() as conn:
            expire_deliveries_of_all_owners(conn, now=int(time.time()), sending_grace_s=120)
        summary = (await self._summaries(auth))[notifier_id]
        self.assertEqual(
            (summary["lastState"], summary["retryingCount"], summary["notDeliveredLast24hCount"]),
            ("failed", 0, 1),
        )

    async def test_written_delivery_is_shown_as_delivered(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        key = self._queue(self.admin_owner_id, notifier_id)
        with connect_deliveries_db() as conn:
            OwnedTradeQueue(conn, self.admin_owner_id).record_part_written(
                key, 0, now=int(time.time()),
            )
        self.assertEqual((await self._summaries(auth))[notifier_id]["lastState"], "delivered")

    async def test_another_users_waiting_trades_are_not_in_the_summary(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        other_owner = self.add_user(USER_NAME, USER_PASSWORD)
        theirs = self._queue(other_owner, notifier_id)
        self._fail(other_owner, theirs, next_attempt_at=int(time.time()) + 600)
        self.assertEqual(await self._summaries(auth), {})


class TestSavingANotifierWithWaitingTrades(_WaitingTradesTestCase):
    def _queue_notifier_row_count(self) -> int:
        with connect_deliveries_db() as conn:
            (count,) = conn.execute("SELECT COUNT(*) FROM trade_queue_notifiers").fetchone()
        return int(count)

    async def test_save_makes_its_waiting_trades_due_at_once(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        key = self._queue(self.admin_owner_id, notifier_id)
        later = int(time.time()) + 6 * 3600
        self._fail(self.admin_owner_id, key, next_attempt_at=later)

        with self._built_as_a_queued_notifier(notifier_id):
            resp = await self.client.patch(
                f"{NOTIFIERS_PATH}/{notifier_id}", json={"type": "webhook", "name": "Renamed"},
                headers={**auth, **CSRF_HEADERS},
            )
        self.assertEqual(resp.status, 200, await resp.text())
        row = self._row(self.admin_owner_id, key)
        self.assertLess(row["next_attempt_at"], later - 3600)
        self.assertEqual(row["state"], "waiting")
        self.assertEqual(row["keep_until"], row["queued_at"] + 2 * _DAY_S)
        with connect_deliveries_db() as conn:
            state = OwnedTradeQueue(conn, self.admin_owner_id).get_notifier_state(notifier_id)
        self.assertEqual(state.try_round, 1)

    async def test_save_does_not_touch_another_users_waiting_trades(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        other_owner = self.add_user(USER_NAME, USER_PASSWORD)
        theirs = self._queue(other_owner, notifier_id)
        later = int(time.time()) + 6 * 3600
        self._fail(other_owner, theirs, next_attempt_at=later)

        with self._built_as_a_queued_notifier(notifier_id):
            resp = await self.client.patch(
                f"{NOTIFIERS_PATH}/{notifier_id}", json={"type": "webhook", "name": "Renamed"},
                headers={**auth, **CSRF_HEADERS},
            )
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(self._queue_notifier_row_count(), 1)
        self.assertEqual(self._row(other_owner, theirs)["next_attempt_at"], later)
        with connect_deliveries_db() as conn:
            self.assertEqual(
                OwnedTradeQueue(conn, other_owner).get_notifier_state(notifier_id).try_round, 0,
            )

    async def test_save_that_is_refused_changes_nothing(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        key = self._queue(self.admin_owner_id, notifier_id)
        later = int(time.time()) + 6 * 3600
        self._fail(self.admin_owner_id, key, next_attempt_at=later)
        with self._built_as_a_queued_notifier(notifier_id):
            resp = await self.client.patch(
                f"{NOTIFIERS_PATH}/{notifier_id}",
                json={"type": "webhook", "relays": ["nowhere"]},
                headers={**auth, **CSRF_HEADERS},
            )
        self.assertEqual(resp.status, 400)
        self.assertEqual(self._row(self.admin_owner_id, key)["next_attempt_at"], later)

    async def test_save_of_a_webhook_does_not_open_the_deliveries_db(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        with patch(
            "relay_core.deliveries.trade_queue.notifier_changes.connect",
            side_effect=AssertionError("A webhook has no waiting trades"),
        ) as connect_for_the_queue:
            resp = await self.client.patch(
                f"{NOTIFIERS_PATH}/{notifier_id}", json={"type": "webhook", "name": "Renamed"},
                headers={**auth, **CSRF_HEADERS},
            )
        self.assertEqual(resp.status, 200, await resp.text())
        connect_for_the_queue.assert_not_called()
        self.assertEqual(self._queue_notifier_row_count(), 0)


class TestDeletingANotifierWithWaitingTrades(_WaitingTradesTestCase):
    async def test_deletion_deletes_its_waiting_trades(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        key = self._queue(self.admin_owner_id, notifier_id)
        resp = await self.client.delete(
            f"{NOTIFIERS_PATH}/{notifier_id}", headers={**auth, **CSRF_HEADERS},
        )
        self.assertEqual(resp.status, 204)
        row = self._row(self.admin_owner_id, key)
        self.assertEqual(
            (row["state"], row["last_error"], row["is_loss_reported"]),
            ("failed", "Notifier was deleted", 1),
        )
        self.assertEqual(self._part_count(self.admin_owner_id), 0)

    async def test_deletion_leaves_another_users_waiting_trades(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        other_owner = self.add_user(USER_NAME, USER_PASSWORD)
        theirs = self._queue(other_owner, notifier_id)
        await self.client.delete(
            f"{NOTIFIERS_PATH}/{notifier_id}", headers={**auth, **CSRF_HEADERS},
        )
        self.assertEqual(self._row(other_owner, theirs)["state"], "waiting")
        self.assertEqual(self._part_count(other_owner), 1)

    async def test_user_cannot_delete_another_users_notifier_or_its_waiting_trades(self) -> None:
        admin_auth = await self._login()
        notifier_id = (await self._create(admin_auth))["id"]
        key = self._queue(self.admin_owner_id, notifier_id)
        self.add_user(USER_NAME, USER_PASSWORD)
        user_auth = await self._login(USER_PASSWORD, USER_NAME)
        for method in (self.client.delete, self.client.patch):
            resp = await method(
                f"{NOTIFIERS_PATH}/{notifier_id}", json={"type": "webhook", "name": "x"},
                headers={**user_auth, **CSRF_HEADERS},
            )
            self.assertEqual(resp.status, 404)
        row = self._row(self.admin_owner_id, key)
        self.assertEqual((row["state"], row["next_attempt_at"]), ("waiting", row["queued_at"]))
        self.assertEqual(self._part_count(self.admin_owner_id), 1)


class TestTryingWaitingTradesOnRequest(_WaitingTradesTestCase):
    def _path(self, notifier_id: str) -> str:
        return f"{NOTIFIERS_PATH}/{notifier_id}/try-waiting-trades"

    async def _notifier_with_held_trades(self, auth: dict[str, str]) -> tuple[str, DeliveryKey, int]:
        notifier_id = (await self._create(auth))["id"]
        key = self._queue(self.admin_owner_id, notifier_id)
        later = int(time.time()) + 6 * 3600
        self._fail(self.admin_owner_id, key, next_attempt_at=later)
        return notifier_id, key, later

    async def test_waiting_trades_are_due_at_once(self) -> None:
        auth = await self._login()
        notifier_id, key, later = await self._notifier_with_held_trades(auth)
        with self._built_as_a_queued_notifier(notifier_id):
            resp = await self.client.post(
                self._path(notifier_id), headers={**auth, **CSRF_HEADERS},
            )
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual((await resp.json())["id"], notifier_id)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        row = self._row(self.admin_owner_id, key)
        self.assertLess(row["next_attempt_at"], later - 3600)
        # Unlike a save, it changes nothing else of what waits.
        self.assertEqual(row["keep_until"], row["queued_at"] + 7 * _DAY_S)

    async def test_nothing_is_tried_after_a_send_without_an_answer(self) -> None:
        auth = await self._login()
        notifier_id, key, later = await self._notifier_with_held_trades(auth)
        with connect_deliveries_db() as conn:
            queue = OwnedTradeQueue(conn, self.admin_owner_id)
            self.assertTrue(queue.begin_send(
                key, 0, seen_unanswered_send_count=0, try_round=0, now=int(time.time()),
            ))
            # The answer is the same while the send is going on.
            await self._assert_not_tried(auth, notifier_id)
            queue.end_send(key, 0, "no_answer")
        await self._assert_not_tried(auth, notifier_id)
        self.assertEqual(self._row(self.admin_owner_id, key)["next_attempt_at"], later)

    async def _assert_not_tried(self, auth: dict[str, str], notifier_id: str) -> None:
        with self._built_as_a_queued_notifier(notifier_id):
            resp = await self.client.post(
                self._path(notifier_id), headers={**auth, **CSRF_HEADERS},
            )
        self.assertEqual(resp.status, 409)
        self.assertEqual((await resp.json())["error"], (
            "The last write is still going on or got no answer, so its trades may already "
            "be written. The next try comes on its own"
        ))

    async def test_notifier_that_keeps_no_trades_waiting_is_refused(self) -> None:
        auth = await self._login()
        notifier_id = (await self._create(auth))["id"]
        with patch(
            "relay_core.console.notifiers.routes.try_waiting_trades_on_request",
        ) as try_on_request:
            resp = await self.client.post(
                self._path(notifier_id), headers={**auth, **CSRF_HEADERS},
            )
        self.assertEqual(resp.status, 400)
        try_on_request.assert_not_called()

    async def test_unknown_notifier_is_not_found(self) -> None:
        auth = await self._login()
        resp = await self.client.post(self._path("nowhere"), headers={**auth, **CSRF_HEADERS})
        self.assertEqual(resp.status, 404)

    async def test_deliveries_db_that_cannot_be_written_is_said(self) -> None:
        auth = await self._login()
        notifier_id, _key, _later = await self._notifier_with_held_trades(auth)
        with self._built_as_a_queued_notifier(notifier_id), patch(
            "relay_core.console.notifiers.routes.try_waiting_trades_on_request",
            return_value="queue_not_writable",
        ):
            resp = await self.client.post(
                self._path(notifier_id), headers={**auth, **CSRF_HEADERS},
            )
        self.assertEqual(resp.status, 503)

    async def test_requests_are_limited(self) -> None:
        auth = await self._login()
        notifier_id, _key, _later = await self._notifier_with_held_trades(auth)
        other_id = (await self._create(auth, name="Another notifier"))["id"]
        answers = []
        with self._built_as_a_queued_notifier(notifier_id):
            for _ in range(MAX_REQUESTED_TRIES_PER_MINUTE + 1):
                resp = await self.client.post(
                    self._path(notifier_id), headers={**auth, **CSRF_HEADERS},
                )
                answers.append((resp.status, "Retry-After" in resp.headers))
        self.assertEqual(answers, [(200, False)] * MAX_REQUESTED_TRIES_PER_MINUTE + [(429, True)])
        # Each notifier has its own count.
        with self._built_as_a_queued_notifier(other_id):
            resp = await self.client.post(self._path(other_id), headers={**auth, **CSRF_HEADERS})
        self.assertEqual(resp.status, 200)

    async def test_requests_count_with_the_saves_and_test_rows_of_their_owner(self) -> None:
        auth = await self._login()
        notifier_id, _key, _later = await self._notifier_with_held_trades(auth)
        state = self.client.app[CONSOLE_STATE_KEY]
        for _ in range(MAX_SHEET_CHANGES_PER_MINUTE):
            enforce_change_limit(state, self.admin_owner_id)
        with self._built_as_a_queued_notifier(notifier_id):
            resp = await self.client.post(
                self._path(notifier_id), headers={**auth, **CSRF_HEADERS},
            )
        self.assertEqual(resp.status, 429)
