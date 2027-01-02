"""Unit tests for the rows of a part: what each failure of the code or the sandbox means."""

import json
from unittest.mock import patch

from relay_core.deliveries.trade_queue.code_error import CodeErrorDetail, CodeLine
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
    OUT_OF_TIME_REASON,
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
from relay_core.user_code_sandbox.reply import (
    Cell,
    CodeStackFrame,
    SheetRow,
    SheetRowError,
    UserCodeError,
)

_STACK = (CodeStackFrame("ZZfunction", 2), CodeStackFrame(None, 7))


class TestBuildRows(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.code_runs = FakeCodeRuns()
        patcher = patch(
            "relay_core.deliveries.trade_queue.code_runs.run_user_code", self.code_runs,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _build(
        self, count: int = 1, *, limit_s: float | None = None, saves_last_code_error: bool = True,
        code: str = CODE,
    ) -> list[list[Cell]]:
        return build_rows(
            code,
            [QueuedTrade(trade=trade, broker="ibkr", relay_id=IBKR) for trade in make_trades(count)],
            owner_id=OWNER, notifier_id="s1", limit_s=limit_s,
            saves_last_code_error=saves_last_code_error,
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
        cases: list[tuple[Exception, FailureCause, str, str | CodeErrorDetail]] = [
            (UserCodeError("ZZ x", 1, "syntax_error"), "code", "The code does not parse",
             CodeErrorDetail("The code does not parse", "ZZ x", 1, (), (CodeLine(1, CODE),))),
            (UserCodeError("ZZ x", None, "timed_out"), "code", "The code ran out of time",
             CodeErrorDetail("The code ran out of time", "ZZ x", None, (), ())),
            (UserCodeError("ZZ x", None, "crashed"), "code", "The code crashed",
             CodeErrorDetail("The code crashed", "ZZ x", None, (), ())),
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
        for error, cause, reason, for_owner in cases:
            self.code_runs.errors = [error]
            with self.subTest(reason), self.assertRaises(QueuedSendError) as raised:
                self._build()
            failure = raised.exception
            self.assertEqual(
                (
                    failure.outcome, failure.cause, failure.reason,
                    failure.code_error or failure.owner_detail,
                ),
                ("not_sent", cause, reason, for_owner),
            )
            self.assertEqual(failure.counts_towards_pause, cause == "code")
            self.assertNotIn("ZZ", f"{failure} {failure.reason}")

    def test_code_that_fails_for_one_trade(self) -> None:
        code = "\n".join(f"// ZZ line {number}" for number in range(1, 10))
        self.code_runs.cells_by_code[code] = lambda run: (
            SheetRowError("ZZ x", 2, _STACK) if run.trade.orderId == "ORD2" else ["fine"]
        )
        with self.assertRaises(QueuedSendError) as raised:
            self._build(3, code=code)
        failure = raised.exception
        self.assertEqual((failure.outcome, failure.cause), ("not_sent", "trade"))
        self.assertTrue(failure.counts_towards_pause)
        self.assertEqual(failure.reason, "The code failed for a trade")
        detail = failure.code_error
        assert detail is not None
        self.assertRegex(detail.what_failed, "^The code failed for the trade of ZZSYMBOL at 2025")
        self.assertEqual((detail.message, detail.line, detail.stack), ("ZZ x", 2, _STACK))
        self.assertEqual(detail.code_lines, (
            CodeLine(2, "// ZZ line 2"), CodeLine(7, "// ZZ line 7"),
        ))
        # A repr can end up in a log.
        self.assertNotIn("ZZ", f"{failure} {failure.reason} {failure.owner_detail} {detail!r}")

    def test_error_that_is_not_to_be_saved_goes_no_further(self) -> None:
        self.code_runs.cells_by_code[CODE] = lambda run: SheetRowError("ZZ x", 2, _STACK)
        for errors in ([], [UserCodeError("ZZ x", 3, "crashed")]):
            self.code_runs.errors = list(errors)
            with self.assertRaises(QueuedSendError) as raised:
                self._build(saves_last_code_error=False)
            failure = raised.exception
            self.assertIsNone(failure.code_error)
            self.assertEqual(failure.owner_detail, "")
            self.assertTrue(failure.counts_towards_pause)

    def test_no_turn_is_not_a_failure(self) -> None:
        self.code_runs.errors = [SandboxBusyError("busy")]
        with self.assertRaises(PartMustWaitError) as busy:
            self._build()
        with DELIVERY_CODE_TURNS.take_turn(OWNER, wait_limit_s=1), \
             self.assertRaises(PartMustWaitError) as no_turn:
            self._build(limit_s=0.05)
        # A direct send tells its owner that the code of others was the cause.
        self.assertTrue(busy.exception.waits_for_code_turn)
        self.assertTrue(no_turn.exception.waits_for_code_turn)

    def test_limited_run_waits_for_its_turn_as_long_as_another_users_run_can_last(self) -> None:
        with patch(
            "relay_core.notifier.google_sheet.code_rows.run_code_for_delivery",
            side_effect=SandboxBusyError("busy"),
        ) as run:
            for limit_s in (10.0, 3.0, None):
                with self.assertRaises(PartMustWaitError):
                    self._build(limit_s=limit_s)
        self.assertEqual(
            [(call.kwargs["turn_wait_limit_s"], call.kwargs["total_limit_s"])
             for call in run.call_args_list],
            # All but the 2 seconds the run keeps, and half of a short time.
            [(8.0, 10.0), (1.5, 3.0), (30.0, None)],
        )

    def test_limited_run_that_is_cut_off_is_out_of_time_and_not_a_failure_of_the_server(
        self,
    ) -> None:
        self.code_runs.errors = [SandboxTooSlowError("slow")]
        with self.assertRaises(QueuedSendError) as raised:
            self._build(limit_s=8.0)
        failure = raised.exception
        self.assertEqual(
            (failure.outcome, failure.cause, failure.reason, failure.counts_towards_pause),
            ("not_sent", "destination", OUT_OF_TIME_REASON, False),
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
