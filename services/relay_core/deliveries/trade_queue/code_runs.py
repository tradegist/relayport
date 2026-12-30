"""Running a user's code for a delivery, and the numbers of each run.

``run_code_for_delivery`` is the only way a notifier runs a user's code for
a delivery. It takes the owner's turn (``code_turns``), runs the code in the
user code sandbox, and records one row: how many trades, how many bytes, how
long it waited and ran, and how it ended. Never the code, a cell, an error
text or anything of a trade.

The row is a convenience for whoever tunes the limits: when it cannot be
written, the run's result stands and a line is logged.
"""

import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.client import (
    SOCKET_PATH,
    RunMeasurement,
    SandboxBusyError,
    SandboxError,
    UserCodeInput,
    run_user_code,
)
from relay_core.user_code_sandbox.limits import DELIVERY_DEADLINE_S
from relay_core.user_code_sandbox.reply import SheetRow, SheetRowError, UserCodeError
from relay_core.versioned_db import SchemaVersionError

from ..store import connect
from .code_turns import DELIVERY_CODE_TURNS, CodeTurnNotTakenError, CodeTurns
from .store import write_transaction

log = logging.getLogger("deliveries.trade_queue")

# How a run ended.
#   done      — every trade has a row.
#   failed    — the code failed, as a whole or for a trade.
#   timed_out — the code ran out of time.
#   refused   — it did not run: too many runs were waiting.
#   no_answer — the container gave no usable answer, or none in time.
CodeRunOutcome = Literal["done", "failed", "timed_out", "refused", "no_answer"]


@dataclass(frozen=True, slots=True)
class CodeRun:
    """The numbers of one run."""

    notifier_id: str
    ran_at: int
    trade_count: int
    request_bytes: int
    # For its turn in the relay and then in the container.
    waited_ms: int
    ran_ms: int
    outcome: CodeRunOutcome


class OwnedCodeRuns:
    """The numbers of the runs of one owner's code."""

    def __init__(self, conn: sqlite3.Connection, owner_id: OwnerId) -> None:
        self._conn = conn
        self._owner_id = owner_id

    def record_run(self, run: CodeRun) -> None:
        with write_transaction(self._conn):
            self._conn.execute(
                "INSERT INTO user_code_runs (owner_id, notifier_id, ran_at, trade_count,"
                " request_bytes, waited_ms, ran_ms, outcome) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self._owner_id, run.notifier_id, run.ran_at, run.trade_count,
                    run.request_bytes, run.waited_ms, run.ran_ms, run.outcome,
                ),
            )

    def list_runs(self, *, since: int) -> list[CodeRun]:
        """Return the owner's runs from *since* on, oldest first."""
        return [
            CodeRun(
                notifier_id=notifier_id, ran_at=ran_at, trade_count=trade_count,
                request_bytes=request_bytes, waited_ms=waited_ms, ran_ms=ran_ms,
                outcome=_to_outcome(outcome),
            )
            for notifier_id, ran_at, trade_count, request_bytes, waited_ms, ran_ms, outcome
            in self._conn.execute(
                "SELECT notifier_id, ran_at, trade_count, request_bytes, waited_ms, ran_ms,"
                "  outcome FROM user_code_runs WHERE owner_id = ? AND ran_at >= ?"
                " ORDER BY ran_at, rowid",
                (self._owner_id, since),
            ).fetchall()
        ]


def _to_outcome(raw: str) -> CodeRunOutcome:
    for outcome in ("done", "failed", "timed_out", "refused", "no_answer"):
        if raw == outcome:
            return outcome
    raise RuntimeError(f"Deliveries db holds an unknown outcome {raw!r} of a code run")


def _record(owner_id: OwnerId, run: CodeRun) -> None:
    try:
        with connect() as conn:
            OwnedCodeRuns(conn, owner_id).record_run(run)
    except (sqlite3.Error, OSError, SchemaVersionError) as exc:
        # The type only: the message can hold a file path.
        log.warning(
            "The numbers of a code run of notifier %s were not recorded (%s)",
            run.notifier_id, type(exc).__name__,
        )


def run_code_for_delivery(
    code: str,
    inputs: Sequence[UserCodeInput],
    *,
    owner_id: OwnerId,
    notifier_id: str,
    turn_wait_limit_s: float,
    total_limit_s: float | None = None,
    turns: CodeTurns = DELIVERY_CODE_TURNS,
    socket_path: str = SOCKET_PATH,
    deadline_s: float = DELIVERY_DEADLINE_S,
    clock: Callable[[], float] = time.time,
) -> list[SheetRow | SheetRowError]:
    """Run *code* for the trades of one part, when the owner's turn comes.

    Blocks for up to *turn_wait_limit_s* for the turn and then *deadline_s*
    for the run, and for no more than *total_limit_s* in all when it is
    given: a longer wait then leaves less for the run. Records the numbers
    of the run whatever its outcome.

    Raises:
        CodeTurnNotTakenError: No turn came in time. The code did not run.
        UserCodeError: The user's code failed as a whole.
        UserCodeRequestError: The code or the trades are too large to send.
            Nothing ran and nothing is recorded.
        SandboxError: The container gave no usable answer.
    """
    measurement = RunMeasurement()
    turn_waited_ms = int(turn_wait_limit_s * 1000)
    outcome: CodeRunOutcome | None = None
    try:
        with turns.take_turn(owner_id, wait_limit_s=turn_wait_limit_s) as turn_waited_s:
            turn_waited_ms = int(turn_waited_s * 1000)
            if total_limit_s is not None:
                deadline_s = min(deadline_s, total_limit_s - turn_waited_s)
            results = run_user_code(
                code, inputs, kind="delivery", deadline_s=deadline_s,
                socket_path=socket_path, measurement=measurement,
            )
        has_failed_trade = any(isinstance(result, SheetRowError) for result in results)
        outcome = "failed" if has_failed_trade else "done"
        return results
    except CodeTurnNotTakenError:
        outcome = "refused"
        raise
    except UserCodeError as exc:
        outcome = "timed_out" if exc.failure == "timed_out" else "failed"
        raise
    except SandboxBusyError:
        outcome = "refused"
        raise
    except SandboxError:
        outcome = "no_answer"
        raise
    finally:
        if outcome is not None:
            container_waited_ms = measurement.waited_ms or 0
            _record(owner_id, CodeRun(
                notifier_id=notifier_id,
                ran_at=int(clock()),
                trade_count=len(inputs),
                request_bytes=measurement.request_bytes,
                waited_ms=turn_waited_ms + container_waited_ms,
                ran_ms=max(measurement.total_ms - container_waited_ms, 0),
                outcome=outcome,
            ))
