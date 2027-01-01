"""Unit tests for the rows of a part: what each failure of the code or the sandbox means."""

import json
from unittest.mock import patch

from relay_core.deliveries.trade_queue.code_turns import DELIVERY_CODE_TURNS
from relay_core.deliveries.trade_queue.test_support import (
    IBKR,
    OWNER,
    QueueTestCase,
    make_trade,
    make_trades,
)
from relay_core.notifier.google_sheet.code_rows import build_rows
from relay_core.notifier.google_sheet.test_support import CELL, CODE, FakeCodeRuns
from relay_core.notifier.queued_notifier import (
    FailureCause,
    PartMustWaitError,
    QueuedSendError,
    QueuedTrade,
)
from relay_core.user_code_sandbox.client import (
    SandboxBusyError,
    SandboxError,
    SandboxTooSlowError,
    SandboxUnreachableError,
    UserCodeRequestError,
)
from relay_core.user_code_sandbox.reply import Cell, SheetRow, SheetRowError, UserCodeError


class TestBuildRows(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.code_runs = FakeCodeRuns()
        patcher = patch(
            "relay_core.deliveries.trade_queue.code_runs.run_user_code", self.code_runs,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _build(self, count: int = 1, *, limit_s: float | None = None) -> list[list[Cell]]:
        return build_rows(
            CODE,
            [QueuedTrade(trade=trade, broker="ibkr", relay_id=IBKR) for trade in make_trades(count)],
            owner_id=OWNER, notifier_id="s1", limit_s=limit_s,
        )

    def test_one_row_per_trade_in_order(self) -> None:
        self.assertEqual(self._build(3), [["ORD1", CELL], ["ORD2", CELL], ["ORD3", CELL]])
        self.assertEqual(self.code_runs.runs, [(CODE, ["ORD1", "ORD2", "ORD3"])])

    def test_code_gets_the_trade_whole_and_its_relay(self) -> None:
        with patch.object(self.code_runs, "cells_by_code", {
            CODE: lambda run: [run.to_context().model_dump_json()],
        }):
            [[context_json]] = self._build()
        assert isinstance(context_json, str)
        self.assertEqual(json.loads(context_json), {
            "trade": json.loads(make_trade(1).model_dump_json()),
            "relay": {"id": IBKR, "broker": "ibkr"},
        })

    def test_what_each_failure_means(self) -> None:
        cases: list[tuple[Exception, FailureCause, str, str]] = [
            (UserCodeError("ZZ x", 3, "syntax_error"), "code", "The code does not parse",
             "The code does not parse, line 3: ZZ x"),
            (UserCodeError("ZZ x", None, "timed_out"), "code", "The code ran out of time",
             "The code ran out of time: ZZ x"),
            (UserCodeError("ZZ x", None, "crashed"), "code", "The code crashed",
             "The code crashed: ZZ x"),
            (UserCodeRequestError("ZZ x"), "trade", "The trade is too large",
             "This trade is too large for the code to read"),
            (SandboxUnreachableError("down"), "server",
             "The user code sandbox is not running",
             "The sandbox that runs the code did not answer"),
            (SandboxTooSlowError("slow"), "server",
             "The user code sandbox did not answer in time",
             "The sandbox that runs the code did not answer"),
            (SandboxError("odd"), "server", "The user code sandbox gave no usable answer",
             "The sandbox that runs the code did not answer"),
        ]
        for error, cause, reason, owner_detail in cases:
            self.code_runs.errors = [error]
            with self.subTest(reason), self.assertRaises(QueuedSendError) as raised:
                self._build()
            failure = raised.exception
            self.assertEqual(
                (failure.outcome, failure.cause, failure.reason, failure.owner_detail),
                ("not_sent", cause, reason, owner_detail),
            )
            self.assertEqual(failure.counts_towards_pause, cause == "code")
            self.assertNotIn("ZZ", f"{failure} {failure.reason}")

    def test_code_that_fails_for_one_trade(self) -> None:
        self.code_runs.cells_by_code[CODE] = lambda run: (
            SheetRowError("ZZ x", 2) if run.trade.orderId == "ORD2" else ["fine"]
        )
        with self.assertRaises(QueuedSendError) as raised:
            self._build(3)
        failure = raised.exception
        self.assertEqual((failure.outcome, failure.cause), ("not_sent", "trade"))
        self.assertTrue(failure.counts_towards_pause)
        self.assertEqual(failure.reason, "The code failed for a trade")
        self.assertIn("ZZSYMBOL", failure.owner_detail)
        self.assertIn("line 2: ZZ x", failure.owner_detail)
        self.assertNotIn("ZZ", f"{failure} {failure.reason}")

    def test_no_turn_is_not_a_failure(self) -> None:
        self.code_runs.errors = [SandboxBusyError("busy")]
        with self.assertRaises(PartMustWaitError):
            self._build()
        with DELIVERY_CODE_TURNS.take_turn(OWNER, wait_limit_s=1), \
             self.assertRaises(PartMustWaitError):
            self._build(limit_s=0.05)

    def test_direct_send_waits_half_of_its_time_for_the_turn(self) -> None:
        with patch(
            "relay_core.notifier.google_sheet.code_rows.run_code_for_delivery",
            side_effect=SandboxBusyError("busy"),
        ) as run:
            for limit_s in (8.0, None):
                with self.assertRaises(PartMustWaitError):
                    self._build(limit_s=limit_s)
        self.assertEqual(
            [(call.kwargs["turn_wait_limit_s"], call.kwargs["total_limit_s"])
             for call in run.call_args_list],
            [(4.0, 8.0), (30.0, None)],
        )

    def test_run_with_a_row_missing_writes_nothing(self) -> None:
        with patch(
            "relay_core.notifier.google_sheet.code_rows.run_code_for_delivery",
            return_value=[SheetRow(["x"])],
        ), self.assertRaisesRegex(RuntimeError, "1 rows for 2 trades"):
            self._build(2)

    def test_limited_time_covers_the_run(self) -> None:
        self._build(limit_s=8.0)
        self._build()
        self.assertLessEqual(self.code_runs.deadlines_s[0], 8.0)
        self.assertEqual(self.code_runs.deadlines_s[1], 30.0)

    def test_nothing_of_a_run_is_logged(self) -> None:
        self.code_runs.errors = [UserCodeError("ZZ x", 3, "crashed")]
        with self.assertRaises(QueuedSendError):
            self._build()
        self._build()
        for line in self.log_lines:
            self.assertNotIn("ZZ", line)
