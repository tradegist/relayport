"""Shared helpers for the tests of the Google Sheet notifier.

Named ``test_*`` so that it stays out of the Docker image like every other
test file. It holds no tests.
"""

from collections.abc import Callable, Sequence
from typing import Any

from relay_core.notifier.google_sheet.record import GoogleSheetRecord
from relay_core.notifier.google_sheet.settings import GoogleSheetSettings, NoSecrets
from relay_core.notifier.google_sheet.sheet_access import CheckedSheet, SheetTarget
from relay_core.notifier.queued_notifier import WritePlace
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.client import UserCodeInput
from relay_core.user_code_sandbox.reply import Cell, SheetRow, SheetRowError

# Texts that must never be in a log or an email.
CODE = "return ['ZZ-CODE', $context.trade.orderId];"
FILE_NAME = "ZZ-FILE-NAME"
SHEET_NAME = "ZZ-SHEET-NAME"
CELL = "ZZ-CELL"

NOW_ISO = "2026-01-01T00:00:00Z"


def make_record(
    notifier_id: str = "s1",
    *,
    owner_id: OwnerId,
    connection_id: str = "connection-1",
    file_id: str = "file-id-0123456789",
    sheet_id: int = 0,
    code: str = CODE,
    keep_unsent_days: int = 7,
    save_last_code_error: bool = True,
    enabled: bool = True,
    relays: list[RelayId] | None = None,
) -> GoogleSheetRecord:
    return GoogleSheetRecord(
        id=notifier_id, owner_id=owner_id, name=f"Notifier {notifier_id}", enabled=enabled,
        relays=relays,
        settings=GoogleSheetSettings(
            connectionId=connection_id, fileId=file_id, sheetId=sheet_id, sandboxCode=code,
            keepUnsentDays=keep_unsent_days, saveLastCodeError=save_last_code_error,
            fileName=FILE_NAME, sheetName=SHEET_NAME,
        ),
        secrets=NoSecrets(), created_at=NOW_ISO, updated_at=NOW_ISO,
        turned_on_at=None, relayport_pause=None,
    )


def cells_of_order(run: UserCodeInput) -> list[Cell]:
    return [run.trade.orderId, CELL]


class FakeCodeRuns:
    """Stands for ``run_user_code``: gives cells without running anything.

    ``cells_by_code`` holds what a code returns for a trade, ``cells_of_order``
    for one that is not listed. ``errors`` are used up one per run.
    """

    def __init__(self) -> None:
        self.cells_by_code: dict[str, Callable[[UserCodeInput], list[Cell] | SheetRowError]] = {}
        self.errors: list[Exception] = []
        # The code and the order ids of every run, and the time it was given.
        self.runs: list[tuple[str, list[str]]] = []
        self.kinds: list[str | None] = []
        self.deadlines_s: list[float] = []
        self.before_run: Callable[[], None] | None = None

    def __call__(
        self, code: str, inputs: Sequence[UserCodeInput], **options: Any,
    ) -> list[SheetRow | SheetRowError]:
        self.runs.append((code, [run.trade.orderId for run in inputs]))
        self.kinds.append(options.get("kind"))
        self.deadlines_s.append(options.get("deadline_s") or 0.0)
        if self.before_run is not None:
            self.before_run()
        if self.errors:
            raise self.errors.pop(0)
        to_cells = self.cells_by_code.get(code, cells_of_order)
        results: list[SheetRow | SheetRowError] = []
        for run in inputs:
            cells = to_cells(run)
            results.append(cells if isinstance(cells, SheetRowError) else SheetRow(cells))
        return results


class FakeAppend:
    """Implements ``SheetAppend``."""

    def __init__(self, access: "FakeSheetAccess", rows: Sequence[Sequence[Cell]]) -> None:
        self._access = access
        self._rows = [list(row) for row in rows]
        self.names = access.names

    def send(self, *, limit_s: float | None) -> None:
        self._access.send_limits_s.append(limit_s)
        if self._access.send_errors:
            raise self._access.send_errors.pop(0)
        self._access.rows += self._rows

    def release(self) -> None:
        self._access.held_count -= 1


class FakeWritePlace:
    """Implements ``WritePlace``."""

    def __init__(self, access: "FakeSheetAccess") -> None:
        self._access = access

    def mark_used(self) -> None:
        """What Google counts is not what is tested with it."""

    def release(self) -> None:
        self._access.held_place_count -= 1


class FakeSheetAccess:
    """Implements ``SheetAccess`` without Google. Lists of errors are used up one per call."""

    def __init__(self) -> None:
        self.rows: list[list[Cell]] = []
        self.place_errors: list[Exception] = []
        self.prepare_errors: list[Exception] = []
        self.send_errors: list[Exception] = []
        self.prepared_for: list[tuple[OwnerId, SheetTarget]] = []
        self.prepare_limits_s: list[float | None] = []
        self.send_limits_s: list[float | None] = []
        # Appends that were prepared and not released yet.
        self.held_count = 0
        # The same for the places of writes.
        self.held_place_count = 0
        # What Google calls the file and the sheet now.
        self.names = CheckedSheet(file_name=FILE_NAME, sheet_name=SHEET_NAME)

    def is_set_up(self) -> bool:
        return True

    def check_target(self, owner_id: OwnerId, target: SheetTarget) -> CheckedSheet:
        return self.names

    def take_write_place(self, owner_id: OwnerId, target: SheetTarget) -> WritePlace:
        if self.place_errors:
            raise self.place_errors.pop(0)
        self.held_place_count += 1
        return FakeWritePlace(self)

    def prepare_append(
        self, owner_id: OwnerId, target: SheetTarget, rows: Sequence[Sequence[Cell]],
        *, place: WritePlace, limit_s: float | None,
    ) -> FakeAppend:
        self.prepared_for.append((owner_id, target))
        self.prepare_limits_s.append(limit_s)
        if self.prepare_errors:
            raise self.prepare_errors.pop(0)
        self.held_count += 1
        return FakeAppend(self, rows)
