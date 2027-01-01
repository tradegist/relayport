"""Unit tests for the local stack's fake-failing-days route."""

import os
import time
import unittest
from typing import Any
from unittest.mock import patch

from aiohttp import web

from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.console.test_support import USER_NAME, USER_PASSWORD, ConsoleTestCase
from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.trade_queue.failing_notifiers.pause_job import FailingNotifierPauseJob
from relay_core.deliveries.trade_queue.failing_notifiers.rules import to_epoch
from relay_core.deliveries.trade_queue.store import NotifierQueueState, OwnedTradeQueue
from relay_core.notifier.google_sheet.test_support import make_record
from relay_core.notifier.records import load_records, now_iso, row_from_record
from relay_core.notifier.relay_scope import apply_notifiers
from relay_core.owner_id import OwnerId
from relay_core.routes import create_app
from relay_core.routes.fake_failing_days import FAKE_FAILING_DAYS_PATH

_AUTH = {"Authorization": "Bearer test-token"}
_DAY_S = 86400


def _has_route(app: web.Application) -> bool:
    return FAKE_FAILING_DAYS_PATH in {resource.canonical for resource in app.router.resources()}


class TestFakeFailingDays(ConsoleTestCase):
    async def get_application(self) -> web.Application:
        return create_app(list(self.relays.values()), is_local_stack=True)

    def _add_failing_notifier(
        self, notifier_id: str, *, owner_id: OwnerId | None = None, is_failing: bool = True,
    ) -> None:
        owner = owner_id or self.admin_owner_id
        record = make_record(notifier_id, owner_id=owner)
        with connect() as conn:
            notifiers = OwnedNotifiers(conn, owner)
            row = row_from_record(record)
            notifiers.insert_notifier(row)
            conn.execute(
                "UPDATE notifiers SET turned_on_at = ? WHERE id = ?", (now_iso(), notifier_id),
            )
            conn.commit()
            records = load_records(notifiers.list_notifiers())
        apply_notifiers(self.relays.values(), owner_id=owner, records=records)
        if is_failing:
            with connect_deliveries_db() as conn:
                OwnedTradeQueue(conn, owner).record_counted_failure(
                    notifier_id, try_round=0, now=int(time.time()) + 2,
                )

    def _state(self, notifier_id: str, owner_id: OwnerId | None = None) -> NotifierQueueState:
        with connect_deliveries_db() as conn:
            return OwnedTradeQueue(conn, owner_id or self.admin_owner_id).get_notifier_state(
                notifier_id,
            )

    def _row(self, notifier_id: str) -> NotifierRow:
        with connect() as conn:
            row = OwnedNotifiers(conn, self.admin_owner_id).get_notifier(notifier_id)
        if row is None:
            raise AssertionError("no such notifier")
        return row

    async def _post(self, body: object, relay_id: str = "ibkr") -> tuple[int, Any]:
        resp = await self.client.post(
            f"/relays/{relay_id}/fake-failing-days", json=body, headers=_AUTH,
        )
        return resp.status, await resp.json()

    async def test_the_warning_and_the_pause_come_within_minutes(self) -> None:
        """The way it is used: 6 days, then 1 more."""
        self._add_failing_notifier("s1")
        state = self.app[CONSOLE_STATE_KEY]
        job = FailingNotifierPauseJob(
            state.relays, state.mutation_lock, clock=lambda: time.time() + 5,
        )
        with patch(
            "relay_core.deliveries.trade_queue.alerts.send_alert", return_value="sent",
        ) as send_alert:
            await job.run_once()
            send_alert.assert_not_called()
            status, data = await self._post({"days": 6})
            self.assertEqual((status, data["notifierIds"]), (200, ["s1"]), data)
            await job.run_once()
            self.assertIn("will be paused", send_alert.call_args.kwargs["subject"])
            self.assertTrue(self._row("s1").enabled)
            self.assertEqual((await self._post({"days": 1}))[0], 200)
            await job.run_once()
            self.assertIn("was paused", send_alert.call_args.kwargs["subject"])
        self.assertFalse(self._row("s1").enabled)
        self.assertEqual(self.relays["ibkr"].notifiers, [])

    async def test_only_the_failing_notifiers_of_the_relays_owner_change(self) -> None:
        other_owner = self.add_user(USER_NAME, USER_PASSWORD)
        self._add_failing_notifier("s1")
        self._add_failing_notifier("s2", is_failing=False)
        self._add_failing_notifier("t1", owner_id=other_owner)
        turned_on_at = self._row("s2").turned_on_at
        before = self._state("s1").failing_since or 0
        theirs = self._state("t1", other_owner)
        await self._post({"days": 6})
        self.assertEqual(self._state("s1").failing_since, before - 6 * _DAY_S)
        self.assertEqual(self._row("s2").turned_on_at, turned_on_at)
        self.assertEqual(self._state("t1", other_owner), theirs)
        # The last failure stays a recent one.
        self.assertEqual(self._state("s1").last_counted_failure_at, before)
        self.assertLessEqual(
            to_epoch(self._row("s1").turned_on_at or ""), int(time.time()) - 6 * _DAY_S,
        )

    async def test_what_it_refuses(self) -> None:
        bodies: list[object] = [
            {}, {"days": 0}, {"days": 32}, {"days": "x"}, {"days": 1, "more": 1}, [],
        ]
        for body in bodies:
            with self.subTest(body=body):
                status, data = await self._post(body)
                self.assertEqual(status, 400)
                self.assertIn("1 to 31", data["error"])
        status, data = await self._post({"days": 6})
        self.assertEqual(status, 409)
        self.assertIn("make fake-fill", data["error"])
        self.assertEqual((await self._post({"days": 6}, "nowhere"))[0], 404)

    async def test_needs_the_token(self) -> None:
        resp = await self.client.post("/relays/ibkr/fake-failing-days", json={"days": 6})
        self.assertEqual(resp.status, 401)


class TestWhereItExists(unittest.IsolatedAsyncioTestCase):
    """On the local stack only, and nothing in the env can add it elsewhere."""

    async def test_with_the_argument_and_the_web_console_only(self) -> None:
        tempting_env = {
            "DEBUG_WEBHOOK_PATH": "local-dev", "LOCAL_STACK": "true", "IS_LOCAL_STACK": "true",
            "CLI_ENV": "local", "FAKE_FILL_RELAYS": "ibkr", "API_TOKEN": "t",
            "CONSOLE_PASSWORD": "a-long-enough-password",
        }
        for console, is_local_stack, expected in (
            ("true", True, True), ("true", False, False), ("false", True, False),
            ("false", False, False),
        ):
            with self.subTest(console=console, is_local_stack=is_local_stack), \
                 patch.dict(os.environ, {**tempting_env, "WEB_CONSOLE_ENABLED": console}):
                app = create_app([], is_local_stack=is_local_stack)
                self.assertEqual(_has_route(app), expected)
        with patch.dict(os.environ, {**tempting_env, "WEB_CONSOLE_ENABLED": "true"}):
            self.assertFalse(_has_route(create_app([])))


if __name__ == "__main__":
    unittest.main()
