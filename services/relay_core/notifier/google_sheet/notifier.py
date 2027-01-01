"""The Google Sheet notifier: one row per trade, with the cells the user's code returns."""

import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.reply import Cell

from ..debug_inbox import debug_webhook_url
from ..queued_notifier import (
    DIRECT_SEND_LIMIT_S,
    MIN_DIRECT_WRITE_S,
    OUT_OF_TIME_REASON,
    PartMustWaitError,
    QueuedNotifier,
    QueuedSendError,
    QueuedTrade,
    UnlimitedWritePlace,
    WritePlace,
)
from .code_rows import build_rows
from .debug_rows import send_rows_to_debug_inbox
from .sheet_access import CheckedSheet, SheetAppend, SheetTarget, find_sheet_access
from .stored_names import store_names_given_by_google


@dataclass(frozen=True, slots=True)
class GoogleSheetConfig:
    """What one notifier writes, and where."""

    target: SheetTarget
    # What Google called the file and the sheet when the notifier was stored.
    stored_names: CheckedSheet = field(repr=False)
    sandbox_code: str = field(repr=False)
    keep_unsent_days: int
    saves_last_code_error: bool


@dataclass(frozen=True, slots=True)
class PreparedRows:
    """The rows of one part, and where they go."""

    rows: list[list[Cell]] = field(repr=False)
    # None when they go to the debug inbox, at ``debug_url``.
    append: SheetAppend | None
    debug_url: str = ""


class GoogleSheetNotifier(QueuedNotifier[PreparedRows]):
    """Adds the trades of its owner's relays to a sheet of a Google Sheets file.

    Building one copies values and does nothing else: it happens at every
    start and every live reload, and at every save, of a paused notifier too.
    """

    name = "google_sheet"

    def __init__(
        self,
        config: GoogleSheetConfig,
        *,
        instance_label: str,
        display_name: str,
        owner_id: OwnerId,
    ) -> None:
        super().__init__(
            keep_unsent_days=config.keep_unsent_days,
            saves_last_code_error=config.saves_last_code_error,
            instance_label=instance_label, display_name=display_name, owner_id=owner_id,
        )
        self._config = config
        self._owner_id = owner_id

    @property
    def destination(self) -> str:
        # Without the file's name: logs and alert emails show this.
        return "a Google Sheet"

    @property
    def counts_rows(self) -> bool:
        # The debug inbox is no sheet.
        return not debug_webhook_url()

    def take_write_place(self) -> WritePlace:
        access = None if debug_webhook_url() else find_sheet_access()
        if access is None:
            # Google is not contacted. The next step says so when it should be.
            return UnlimitedWritePlace()
        return access.take_write_place(self._owner_id, self._config.target)

    def prepare_part(
        self, trades: Sequence[QueuedTrade], *, place: WritePlace, limit_s: float | None = None,
    ) -> PreparedRows:
        ends_at = None if limit_s is None else time.monotonic() + limit_s
        rows = build_rows(
            self._config.sandbox_code, trades,
            owner_id=self._owner_id, notifier_id=self.instance_label, limit_s=limit_s,
            saves_last_code_error=self.saves_last_code_error,
        )
        return self._prepare_rows(rows, place=place, ends_at=ends_at)

    def _prepare_rows(
        self, rows: list[list[Cell]], *, place: WritePlace, ends_at: float | None,
    ) -> PreparedRows:
        debug_url = debug_webhook_url()
        if debug_url:
            # Google is not contacted at all, not even to check the file.
            return PreparedRows(rows, append=None, debug_url=debug_url)
        access = find_sheet_access()
        if access is None:
            raise QueuedSendError(
                "No access to Google is registered", reason="Google is not set up",
                outcome="not_sent", cause="server",
                owner_detail="Google is not set up on this RelayPort",
            )
        limit_s = None if ends_at is None else ends_at - time.monotonic()
        if limit_s is not None and limit_s <= 0:
            raise QueuedSendError(
                "No time was left to ask Google", reason=OUT_OF_TIME_REASON,
                outcome="not_sent", cause="destination",
                owner_detail="The code took all the time there was to write the row",
            )
        return PreparedRows(rows, append=access.prepare_append(
            self._owner_id, self._config.target, rows, place=place, limit_s=limit_s,
        ))

    def write_part(self, prepared: PreparedRows, *, limit_s: float | None = None) -> None:
        if prepared.append is None:
            send_rows_to_debug_inbox(
                prepared.debug_url, prepared.rows,
                notifier_id=self.instance_label, limit_s=limit_s,
            )
            return
        prepared.append.send(limit_s=limit_s)

    def release_part(self, prepared: PreparedRows) -> None:
        if prepared.append is None:
            return
        prepared.append.release()
        # Here, where nothing is held and no write waits: between a write and
        # the record of it, nothing may take time.
        if prepared.append.names != self._config.stored_names:
            store_names_given_by_google(
                self._owner_id, self.instance_label, self._config.target, prepared.append.names,
            )

    def write_test(self, text: str) -> None:
        """Add one real row, with *text* in its first cell and nothing else."""
        ends_at = time.monotonic() + DIRECT_SEND_LIMIT_S
        try:
            self._write_test_row(text, ends_at)
        except QueuedSendError as error:
            if not error.can_retry_now or ends_at - time.monotonic() <= MIN_DIRECT_WRITE_S:
                raise
            self._write_test_row(text, ends_at)

    def _write_test_row(self, text: str, ends_at: float) -> None:
        try:
            place = self.take_write_place()
            try:
                self._write_test_row_with(place, text, ends_at)
            finally:
                place.release()
        except PartMustWaitError as wait:
            if wait.reached_limit is not None:
                raise QueuedSendError(
                    "A limit on writes is reached", reason="A limit on writes was reached",
                    outcome="not_sent", cause="destination", reached_limit=wait.reached_limit,
                    owner_detail=(
                        "Not added: too many rows were sent in the last minute. "
                        "Try again in a minute"
                    ),
                ) from None
            raise QueuedSendError(
                "The file had no turn", reason="Another write was going on",
                outcome="not_sent", cause="destination",
                owner_detail=(
                    "Other rows are being added to this Google Sheet. Try again in a few seconds"
                ),
            ) from None

    def _write_test_row_with(self, place: WritePlace, text: str, ends_at: float) -> None:
        prepared = self._prepare_rows(
            [[text]], place=place, ends_at=ends_at - MIN_DIRECT_WRITE_S,
        )
        try:
            self.write_part(prepared, limit_s=ends_at - time.monotonic())
        finally:
            self.release_part(prepared)
