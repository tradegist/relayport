"""Unit tests for running a user's code for a delivery, and its numbers."""

import socket
import tempfile
import threading
from pathlib import Path

from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.code_runs import OwnedCodeRuns, run_code_for_delivery
from relay_core.deliveries.trade_queue.code_turns import CodeTurnNotTakenError, CodeTurns
from relay_core.deliveries.trade_queue.test_support import (
    IBKR,
    NOW,
    OTHER_OWNER,
    OWNER,
    QueueTestCase,
    make_trade,
)
from relay_core.user_code_sandbox.client import (
    SandboxBusyError,
    SandboxError,
    SandboxTooSlowError,
    SandboxUnreachableError,
    UserCodeInput,
    UserCodeRequestError,
)
from relay_core.user_code_sandbox.reply import SheetRow, UserCodeError
from relay_core.user_code_sandbox.test_support import FakeSandbox, Handler, reply_with

_CODE = "return ['ZZ-CODE-TEXT', $context.trade.symbol]"
_ERROR_TEXT = "ZZ-CODE-ERROR-TEXT"


def _inputs(count: int = 2) -> list[UserCodeInput]:
    return [
        UserCodeInput(trade=make_trade(number), broker="ibkr", relay_id=IBKR)
        for number in range(count)
    ]


def _answer_too_late(_connection: socket.socket) -> None:
    threading.Event().wait(0.3)


class TestRunCodeForDelivery(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        # A short path: a Unix socket's is limited to about 100 characters.
        socket_dir = tempfile.TemporaryDirectory(prefix="sb-")
        self.addCleanup(socket_dir.cleanup)
        self.socket_path = str(Path(socket_dir.name) / "s.sock")
        self.turns = CodeTurns()

    def _start(self, handler: Handler) -> None:
        sandbox = FakeSandbox(self.socket_path, handler)
        self.addCleanup(sandbox.close)

    def _run(self, *, count: int = 2, deadline_s: float = 5, turn_wait_limit_s: float = 1) -> object:
        return run_code_for_delivery(
            _CODE, _inputs(count), owner_id=OWNER, notifier_id="q1",
            turn_wait_limit_s=turn_wait_limit_s, turns=self.turns,
            socket_path=self.socket_path, deadline_s=deadline_s, clock=self.clock,
        )

    def _runs(self, owner_id: str = OWNER) -> list[tuple[object, ...]]:
        with connect() as conn:
            return [tuple(row) for row in conn.execute(
                "SELECT notifier_id, ran_at, trade_count, outcome FROM user_code_runs"
                " WHERE owner_id = ?", (owner_id,),
            )]

    def test_rows_are_returned_and_the_run_is_recorded(self) -> None:
        self._start(reply_with({"results": [{"cells": ["x"]}] * 2}, waited_ms=3))
        self.assertEqual(self._run(), [SheetRow(["x"]), SheetRow(["x"])])
        self.assertEqual(self._runs(), [("q1", NOW, 2, "done")])
        with connect() as conn:
            [run] = OwnedCodeRuns(conn, OWNER).list_runs(since=0)
            self.assertEqual(OwnedCodeRuns(conn, OTHER_OWNER).list_runs(since=0), [])
        self.assertGreater(run.request_bytes, len(_CODE))
        self.assertGreaterEqual(run.waited_ms, 0)
        self.assertGreaterEqual(run.ran_ms, 0)

    def test_time_waited_in_the_relay_and_in_the_container_add_up(self) -> None:
        def answer_late(connection: socket.socket) -> None:
            threading.Event().wait(0.08)
            connection.sendall(b'60 {"results":[{"cells":[1]},{"cells":[1]}]}\n')

        self._start(answer_late)
        release = threading.Event()

        def hold_the_turn() -> None:
            with self.turns.take_turn(OTHER_OWNER, wait_limit_s=1):
                release.wait(5)

        holder = threading.Thread(target=hold_the_turn)
        holder.start()
        while not self.turns._is_taken:
            threading.Event().wait(0.001)
        threading.Timer(0.05, release.set).start()
        self._run()
        holder.join(5)
        with connect() as conn:
            [run] = OwnedCodeRuns(conn, OWNER).list_runs(since=0)
        self.assertGreaterEqual(run.waited_ms, 40 + 60)
        self.assertLess(run.ran_ms, 60)

    def test_each_outcome(self) -> None:
        def error(code: str) -> Handler:
            return reply_with({"error": {"code": code, "message": _ERROR_TEXT, "line": 2}})

        failed_trade = {"results": [{"error": {"message": _ERROR_TEXT, "line": 1, "stack": []}}]}
        cases: list[tuple[Handler, type[Exception] | None, str]] = [
            (reply_with(failed_trade), None, "failed"),
            (error("syntax_error"), UserCodeError, "failed"),
            (error("crashed"), UserCodeError, "failed"),
            (error("timed_out"), UserCodeError, "timed_out"),
            (error("busy"), SandboxBusyError, "refused"),
            (error("not_started"), SandboxError, "no_answer"),
            (lambda connection: connection.sendall(b"garbage\n"), SandboxError, "no_answer"),
            (_answer_too_late, SandboxTooSlowError, "no_answer"),
        ]
        for number, (handler, error_class, outcome) in enumerate(cases):
            with self.subTest(outcome=outcome, number=number):
                self.socket_path = f"{self.socket_path[:-6]}{number}.sock"
                self._start(handler)
                self.execute("DELETE FROM user_code_runs")
                if error_class is None:
                    self._run(deadline_s=0.1)
                else:
                    with self.assertRaises(error_class):
                        self._run(deadline_s=0.1)
                self.assertEqual([run[3] for run in self._runs()], [outcome])

    def test_container_that_does_not_run_is_recorded(self) -> None:
        with self.assertRaises(SandboxUnreachableError):
            self._run()
        self.assertEqual([run[3] for run in self._runs()], ["no_answer"])

    def test_run_that_gets_no_turn_did_not_run_and_is_recorded_as_refused(self) -> None:
        self._start(reply_with({"results": []}))
        with self.turns.take_turn(OTHER_OWNER, wait_limit_s=1), \
             self.assertRaises(CodeTurnNotTakenError):
            self._run(turn_wait_limit_s=0.02)
        self.assertEqual([run[3] for run in self._runs()], ["refused"])

    def test_request_that_cannot_be_sent_is_not_a_run(self) -> None:
        with self.assertRaises(UserCodeRequestError):
            self._run(count=26)
        self.assertEqual(self._runs(), [])

    def test_turn_is_free_again_after_a_failure(self) -> None:
        with self.assertRaises(SandboxUnreachableError):
            self._run()
        with self.turns.take_turn(OTHER_OWNER, wait_limit_s=0):
            pass

    def test_numbers_that_cannot_be_recorded_do_not_fail_the_run(self) -> None:
        self._start(reply_with({"results": [{"cells": ["x"]}] * 2}))
        self.execute("DROP TABLE user_code_runs")
        self.assertEqual(self._run(), [SheetRow(["x"]), SheetRow(["x"])])
        self.assertTrue(any("were not recorded" in line for line in self.log_lines))

    def test_numbers_hold_nothing_of_the_code_the_trades_or_the_errors(self) -> None:
        self._start(reply_with(
            {"error": {"code": "crashed", "message": _ERROR_TEXT, "line": 2}},
        ))
        with self.assertRaises(UserCodeError):
            self._run()
        with connect() as conn:
            rows = conn.execute("SELECT * FROM user_code_runs").fetchall()
        stored = repr(rows)
        for text in ("ZZ-CODE", "ZZSYMBOL", "31337", "ZZ-RAW"):
            self.assertNotIn(text, stored)
        self.assert_nothing_of_a_trade_was_said()
        self.assertFalse(any("ZZ-CODE" in line for line in self.log_lines))
