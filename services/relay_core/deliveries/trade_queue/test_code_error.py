"""Unit tests for the last error of a notifier's code: kept, replaced and deleted."""

import unittest
from unittest.mock import patch

from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.all_owners import (
    encrypt_trade_queue_of_all_owners,
    find_trade_queue_key_ids_of_all_owners,
    prune_trade_queue_of_all_owners,
    truncate_write_ahead_file,
)
from relay_core.deliveries.trade_queue.code_error import (
    CodeErrorDetail,
    CodeLine,
    SavedCodeError,
    build_code_error,
    code_error_detail_from_json,
)
from relay_core.deliveries.trade_queue.notifier_changes import (
    end_waiting_trades_of_deleted_notifier,
    try_waiting_trades_at_once,
    try_waiting_trades_on_request,
)
from relay_core.deliveries.trade_queue.store import (
    NotifierQueueState,
    OwnedTradeQueue,
    code_error_place,
)
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    NOW,
    OTHER_OWNER,
    OWNER,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_trade,
    make_trades,
    record_database_work,
    send_failure,
)
from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.stored_value import DamagedValueError, StoredValueError, encrypt_value
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.reply import CodeStackFrame


def _detail(message: str = "ZZ-CODE-ERROR-TEXT") -> CodeErrorDetail:
    return CodeErrorDetail(
        what_failed="The code failed for the trade of ZZSYMBOL", message=message, line=3,
        stack=(CodeStackFrame("toPrice", 3), CodeStackFrame(None, 9)),
        code_lines=(CodeLine(3, "  return zzPrice(trade);"), CodeLine(9, "return [toPrice()];")),
    )


class TestBuildCodeError(unittest.TestCase):
    _CODE = "const a = 1;\r\nconst b = 2;\n  fail(b);\nreturn [a];"

    def _lines(
        self, line: int | None, *stack_lines: int, code: str = _CODE,
    ) -> tuple[CodeLine, ...]:
        return build_code_error(
            code, what_failed="It failed", message="x", line=line,
            stack=[CodeStackFrame(None, number) for number in stack_lines],
        ).code_lines

    def test_has_each_line_that_it_names_once_and_as_written(self) -> None:
        self.assertEqual(self._lines(3, 3, 1, 3), (
            CodeLine(1, "const a = 1;"), CodeLine(3, "  fail(b);"),
        ))
        self.assertEqual(self._lines(4), (CodeLine(4, "return [a];"),))
        self.assertEqual(self._lines(None), ())

    def test_line_that_the_code_does_not_have_is_left_out(self) -> None:
        self.assertEqual(self._lines(5, 4, 99_999), (CodeLine(4, "return [a];"),))
        self.assertEqual(self._lines(0, -1), ())

    def test_only_a_line_break_that_the_sandbox_counts_ends_a_line(self) -> None:
        code = "const a = '\u2028';\x0b\nfail();"
        self.assertEqual(self._lines(2, code=code), (CodeLine(2, "fail();"),))


class _CodeErrorTestCase(QueueTestCase):
    def find(self, notifier_id: str = "q1", owner_id: OwnerId = OWNER) -> SavedCodeError | None:
        with connect() as conn:
            return OwnedTradeQueue(conn, owner_id).find_code_error(notifier_id)

    def save(
        self, notifier_id: str = "q1", *, owner_id: OwnerId = OWNER, try_round: int = 0,
        detail: CodeErrorDetail | None = None, now: int = NOW,
    ) -> None:
        with connect() as conn:
            OwnedTradeQueue(conn, owner_id).record_code_error(
                notifier_id, detail or _detail(), try_round=try_round, now=now,
            )


class TestStored(_CodeErrorTestCase):
    def test_reads_back_whole_and_only_for_its_owner_and_notifier(self) -> None:
        self.save()
        self.assertEqual(self.find(), SavedCodeError(_detail(), at=NOW))
        self.assertIsNone(self.find(owner_id=OTHER_OWNER))
        self.assertIsNone(self.find("q2"))

    def test_only_the_last_one_is_kept(self) -> None:
        self.save()
        self.save(detail=_detail("second"), now=NOW + 5)
        self.assertEqual(self.find(), SavedCodeError(_detail("second"), at=NOW + 5))
        self.assertEqual(self.count_rows("trade_queue_notifiers"), 1)

    def test_error_of_an_attempt_from_before_a_save_is_not_kept(self) -> None:
        """The save may have turned the saving of errors off."""
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).try_at_once("q1", now=NOW)
        self.save(try_round=0)
        self.assertIsNone(self.find())
        self.save(try_round=1)
        self.assertIsNotNone(self.find())

    def test_is_encrypted_and_tied_to_its_place(self) -> None:
        self.save()
        with connect() as conn:
            (stored,) = conn.execute("SELECT code_error FROM trade_queue_notifiers").fetchone()
        for text in ("ZZ-CODE-ERROR-TEXT", "ZZSYMBOL", "toPrice", "zzPrice"):
            self.assertNotIn(text, stored)
        self.save("q2")
        self.save("q1", owner_id=OTHER_OWNER)
        self.execute("UPDATE trade_queue_notifiers SET code_error = ?", (stored,))
        self.assertIsNotNone(self.find())
        for notifier_id, owner_id in (("q2", OWNER), ("q1", OTHER_OWNER)):
            with self.subTest(notifier_id), self.assertRaises(StoredValueError):
                self.find(notifier_id, owner_id)

    def test_error_stored_without_its_lines_is_read_back(self) -> None:
        self.assertEqual(
            code_error_detail_from_json(
                '{"what_failed": "x", "message": "y", "line": 3, "stack": []}',
            ),
            CodeErrorDetail("x", "y", 3, (), ()),
        )

    def test_stored_json_that_is_not_one_is_refused_without_quoting_it(self) -> None:
        self.save()
        self.execute("UPDATE trade_queue_notifiers SET code_error = ?", (
            encrypt_value('{"message": "ZZ"}', code_error_place(OWNER, "q1"), TEST_KEY),
        ))
        with self.assertRaises(DamagedValueError) as raised:
            self.find()
        self.assertNotIn("ZZ", str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)

    def test_repr_quotes_nothing(self) -> None:
        self.assertNotIn("ZZ", repr(SavedCodeError(_detail(), at=NOW)))
        self.assertNotIn("ZZ", repr(CodeLine(3, "return ZZ;")))


class TestDeletedByAWrite(_CodeErrorTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notifier = RecordingQueuedNotifier("q1")

    def _write(self, delivery_id: str, *, part_number: int = 0) -> None:
        with connect() as conn:
            queue = OwnedTradeQueue(conn, OWNER)
            queue.record_part_written(self.keys[delivery_id], part_number, now=NOW)

    def _queue_two(self, *, failed: str) -> None:
        self.keys = {
            delivery_id: self.queue(
                self.notifier, make_trades(30, first=first), delivery_id=delivery_id,
            )
            for delivery_id, first in (("d1", 1), ("d2", 101))
        }
        self.save()
        self.save("q2")
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).record_failure(
                self.keys[failed], error="x", owner_detail="", next_attempt_at=None,
                try_round=0, now=NOW,
            )

    def test_stays_while_a_trade_that_failed_waits(self) -> None:
        self._queue_two(failed="d1")
        self._write("d2")
        self.assertIsNotNone(self.find())
        # The other part of the delivery that failed may hold the trade that fails.
        self._write("d1")
        self.assertIsNotNone(self.find())
        self._write("d1", part_number=1)
        self.assertIsNone(self.find())
        self.assertIsNotNone(self.find("q2"))

    def test_part_that_is_lost_solves_nothing(self) -> None:
        self._queue_two(failed="d1")
        self._write("d1")
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).record_part_lost(
                self.keys["d1"], 1, error="No answer", now=NOW,
            )
        self.assertIsNotNone(self.find())
        self._write("d2")
        self.assertIsNone(self.find())

    def test_direct_send_deletes_it_too(self) -> None:
        self.save()
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).record_direct_success("q1", now=NOW)
        self.assertIsNone(self.find())

    def test_failures_of_another_owner_keep_nothing(self) -> None:
        self._queue_two(failed="d1")
        self._write("d1")
        self._write("d1", part_number=1)
        self.save()
        others = self.queue(RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER), make_trades(1))
        with connect() as conn:
            OwnedTradeQueue(conn, OTHER_OWNER).record_failure(
                others, error="x", owner_detail="", next_attempt_at=None, try_round=0, now=NOW,
            )
        self._write("d2")
        self.assertIsNone(self.find())

    def test_write_of_another_owner_deletes_only_theirs(self) -> None:
        self.save()
        self.save(owner_id=OTHER_OWNER)
        with connect() as conn:
            OwnedTradeQueue(conn, OTHER_OWNER).record_direct_success("q1", now=NOW)
        self.assertIsNotNone(self.find())
        self.assertIsNone(self.find(owner_id=OTHER_OWNER))

    def test_nothing_of_it_stays_in_a_file(self) -> None:
        self.save()
        with connect() as conn:
            (stored,) = conn.execute("SELECT code_error FROM trade_queue_notifiers").fetchone()
            OwnedTradeQueue(conn, OWNER).record_direct_success("q1", now=NOW)
            self.assertTrue(truncate_write_ahead_file(conn))
        for path in self.tmp_dir.iterdir():
            self.assertNotIn(stored[20:80].encode(), path.read_bytes(), path.name)


class TestDeletedByItsOwner(_CodeErrorTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.save()
        self.save(owner_id=OTHER_OWNER)

    def test_a_save_or_a_requested_try_keeps_it(self) -> None:
        try_waiting_trades_at_once(OWNER, "q1", keep_unsent_days=7)
        try_waiting_trades_on_request(OWNER, "q1")
        self.assertIsNotNone(self.find())

    def test_turning_the_saving_off_deletes_it(self) -> None:
        try_waiting_trades_at_once(OWNER, "q1", keep_unsent_days=7, forgets_code_error=True)
        self.assertIsNone(self.find())
        self.assertIsNotNone(self.find(owner_id=OTHER_OWNER))

    def test_turning_the_notifier_on_deletes_it(self) -> None:
        try_waiting_trades_at_once(OWNER, "q1", keep_unsent_days=7, is_turned_on=True)
        self.assertIsNone(self.find())

    def test_deleting_the_notifier_deletes_it(self) -> None:
        end_waiting_trades_of_deleted_notifier(OWNER, "q1")
        self.assertIsNone(self.find())
        self.assertIsNotNone(self.find(owner_id=OTHER_OWNER))

    def test_start_that_was_not_recorded_deletes_what_is_older(self) -> None:
        with connect() as conn:
            queue = OwnedTradeQueue(conn, OWNER)
            queue.record_counted_failure("q1", try_round=0, now=NOW)
            queue.forget_failures_before("q1", NOW)
            self.assertIsNotNone(queue.find_code_error("q1"))
            queue.forget_failures_before("q1", NOW + 1)
            self.assertIsNone(queue.find_code_error("q1"))


class TestReadWithTheStateOfItsNotifier(_CodeErrorTestCase):
    """``get_notifier_state_and_code_error``: one read for what the console's list asks for."""

    def _read_both(self, owner_id: OwnerId = OWNER) -> tuple[NotifierQueueState, SavedCodeError | None]:
        with connect() as conn:
            return OwnedTradeQueue(conn, owner_id).get_notifier_state_and_code_error("q1")

    def test_same_as_the_two_reads(self) -> None:
        with connect() as conn:
            queue = OwnedTradeQueue(conn, OWNER)
            queue.record_notifier_failure("q1", hold_cause="code", try_round=0, now=NOW)
            queue.record_counted_failure("q1", try_round=0, now=NOW)
        self.save()
        with connect() as conn:
            queue = OwnedTradeQueue(conn, OWNER)
            expected = (queue.get_notifier_state("q1"), queue.find_code_error("q1"))
        self.assertIsNotNone(expected[0].failing_since)
        self.assertIsNotNone(expected[1])
        self.assertEqual(self._read_both(), expected)

    def test_state_without_an_error(self) -> None:
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).record_counted_failure("q1", try_round=0, now=NOW)
        state, error = self._read_both()
        self.assertEqual((state.failing_since, error), (NOW, None))

    def test_notifier_the_queue_knows_nothing_of(self) -> None:
        with connect() as conn:
            new_state = OwnedTradeQueue(conn, OWNER).get_notifier_state("never-seen")
        self.assertEqual(self._read_both(), (new_state, None))

    def test_another_owners_is_not_read(self) -> None:
        self.save(owner_id=OTHER_OWNER)
        self.assertIsNone(self._read_both()[1])
        self.assertIsNotNone(self._read_both(OTHER_OWNER)[1])

    def test_it_is_one_statement(self) -> None:
        self.save()
        with record_database_work() as work:
            self._read_both()
        self.assertEqual(len(work.find_statements("trade_queue_notifiers")), 1)


class TestForgetting(_CodeErrorTestCase):
    def test_no_write_lock_is_taken_when_none_is_kept(self) -> None:
        """The upkeep asks every minute for a notifier whose owner does not want it saved."""
        self.save(owner_id=OTHER_OWNER)
        with record_database_work() as work, connect() as conn:
            OwnedTradeQueue(conn, OWNER).forget_code_error("q1")
        self.assertEqual(work.write_transaction_count, 0)
        self.assertIsNotNone(self.find(owner_id=OTHER_OWNER))

    def test_the_one_that_is_kept_is_deleted(self) -> None:
        self.save()
        self.save(owner_id=OTHER_OWNER)
        with record_database_work() as work, connect() as conn:
            OwnedTradeQueue(conn, OWNER).forget_code_error("q1")
        self.assertEqual(work.write_transaction_count, 1)
        self.assertIsNone(self.find())
        self.assertIsNotNone(self.find(owner_id=OTHER_OWNER))


class TestUpkeep(_CodeErrorTestCase):
    """What a save or a deletion could not write is done within a minute, also with 0 days."""

    def setUp(self) -> None:
        super().setUp()
        self.save()

    def _run_with(self, notifier: RecordingQueuedNotifier | None) -> None:
        if notifier is not None:
            self.stored.save(notifier)
        self.make_upkeep().run_once()

    def test_stays_while_its_owner_wants_it(self) -> None:
        self._run_with(RecordingQueuedNotifier("q1", keep_unsent_days=0))
        self.assertIsNotNone(self.find())

    def test_goes_when_its_owner_does_not(self) -> None:
        self._run_with(
            RecordingQueuedNotifier("q1", keep_unsent_days=0, saves_last_code_error=False),
        )
        self.assertIsNone(self.find())

    def test_goes_when_its_notifier_was_turned_on_since(self) -> None:
        """Also for a notifier that does not count as failing, which the pause job leaves out."""
        with connect() as conn:
            self.assertIsNone(OwnedTradeQueue(conn, OWNER).get_notifier_state("q1").failing_since)
        self.save(owner_id=OTHER_OWNER)
        self.stored.save(RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER))
        # A second after the error.
        self.stored.save(RecordingQueuedNotifier("q1"), turned_on_at="2027-01-15T08:00:01Z")
        self.make_upkeep().run_once()
        self.assertIsNone(self.find())
        self.assertIsNotNone(self.find(owner_id=OTHER_OWNER))

    def test_stays_when_it_is_from_after_its_notifier_was_turned_on(self) -> None:
        # The second of the error.
        self.stored.save(RecordingQueuedNotifier("q1"), turned_on_at="2027-01-15T08:00:00Z")
        self.make_upkeep().run_once()
        self.assertIsNotNone(self.find())

    def test_goes_with_its_notifier(self) -> None:
        self._run_with(None)
        self.assertIsNone(self.find())
        self.assertEqual(self.count_rows("trade_queue_notifiers"), 0)


class TestAllOwners(_CodeErrorTestCase):
    def test_old_one_is_deleted(self) -> None:
        self.save()
        self.save("q2", now=NOW + 1)
        with connect() as conn:
            prune_trade_queue_of_all_owners(
                conn, seen_trade_days=5, code_run_days=5, code_error_days=30,
                now=NOW + 30 * DAY_S + 1,
            )
        self.assertIsNone(self.find())
        self.assertIsNotNone(self.find("q2"))

    def test_key_change(self) -> None:
        self.save()
        self.save("q2")
        self.execute(
            "UPDATE trade_queue_notifiers SET code_error = substr(code_error, 1, 40) || 'AAAA'"
            " WHERE notifier_id = 'q2'",
        )
        both_keys = EncryptionKeys(current=OTHER_KEY, previous=TEST_KEY)
        with connect() as conn:
            self.assertEqual(find_trade_queue_key_ids_of_all_owners(conn), {TEST_KEY.key_id})
            encrypt_trade_queue_of_all_owners(conn, both_keys, now=NOW)
            self.assertEqual(find_trade_queue_key_ids_of_all_owners(conn), {OTHER_KEY.key_id})
            again = encrypt_trade_queue_of_all_owners(conn, both_keys, now=NOW)
            self.assertEqual(again.written_count, 0)
            # What cannot be read is dropped, with its time.
            self.assertEqual(
                conn.execute(
                    "SELECT code_error, code_error_at FROM trade_queue_notifiers"
                    " WHERE notifier_id = 'q2'",
                ).fetchone(),
                (None, None),
            )
            conn.commit()
        with patch("relay_core.deliveries.trade_queue.store.get_loaded_key", return_value=OTHER_KEY):
            self.assertEqual(self.find(), SavedCodeError(_detail(), at=NOW))


class TestWorker(_CodeErrorTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notifier = self.stored.save(RecordingQueuedNotifier("q1"))
        self.worker = self.make_worker()

    def test_failure_of_the_code_keeps_its_error_and_says_nothing_of_it(self) -> None:
        self.notifier.prepare_errors = [send_failure("not_sent", "code", code_error=_detail())]
        self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        self.assertEqual(self.find(), SavedCodeError(_detail(), at=NOW))
        self.assertEqual(len(self.emails), 1)
        self.assert_nothing_of_a_trade_was_said()
        self.clock.advance(3600)
        self.worker.work_once()
        self.assertIsNone(self.find())

    def test_another_failure_leaves_the_error_of_the_code(self) -> None:
        self.save()
        self.notifier.write_errors = [send_failure("refused", "destination")]
        self.queue(self.notifier, [make_trade(1)])
        self.worker.work_once()
        self.assertEqual(self.find(), SavedCodeError(_detail(), at=NOW))

    def test_console_that_sees_the_failure_finds_its_error(self) -> None:
        self.notifier.prepare_errors = [send_failure("not_sent", "trade", code_error=_detail())]
        self.queue(self.notifier, [make_trade(1)])
        seen: list[bool] = []
        with patch.object(
            OwnedTradeQueue, "record_failure",
            side_effect=lambda *args, **options: seen.append(self.find() is not None),
        ):
            self.worker.work_once()
        self.assertEqual(seen, [True])
