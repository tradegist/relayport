"""Unit tests for the jobs of the trade queue that go through every owner's rows."""

from relay_core.deliveries.all_owners import prune_deliveries_of_all_owners
from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.all_owners import (
    EXPIRED_ERROR,
    UNREADABLE_ERROR,
    encrypt_trade_queue_of_all_owners,
    expire_deliveries_of_all_owners,
    find_next_wait_end_of_all_owners,
    find_trade_queue_key_ids_of_all_owners,
    list_due_notifiers_of_all_owners,
    list_notifiers_to_check_of_all_owners,
    list_notifiers_with_unreported_losses_of_all_owners,
    prune_trade_queue_of_all_owners,
    read_queue_numbers_of_all_owners,
    truncate_write_ahead_file,
)
from relay_core.deliveries.trade_queue.code_runs import CodeRun, OwnedCodeRuns
from relay_core.deliveries.trade_queue.limits import MAX_CODE_RUNS_PER_OWNER, SENDING_GRACE_S
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    NOW,
    OTHER_OWNER,
    OWNER,
    OWNER_DETAIL,
    RAW_VALUE,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_trade,
    make_trades,
)
from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.stored_value import UnknownKeyError
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY


class _AllOwnersTestCase(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notifier = RecordingQueuedNotifier("q1")
        self.others_notifier = RecordingQueuedNotifier("q9", owner_id=OTHER_OWNER)
        context = connect()
        self.conn = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.queue_store = OwnedTradeQueue(self.conn, OWNER)

    def _expire(self, now: int) -> int:
        return expire_deliveries_of_all_owners(self.conn, now=now, sending_grace_s=SENDING_GRACE_S)


class TestDueNotifiers(_AllOwnersTestCase):
    def test_every_owner_with_something_due(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.clock.advance(5)
        self.queue(self.notifier, [make_trade(9)], delivery_id="d2")
        self.queue(self.others_notifier, make_trades(2))
        due = list_due_notifiers_of_all_owners(self.conn, NOW + 5)
        self.assertEqual(
            sorted((d.owner_id, d.notifier_id, d.oldest_due_at) for d in due),
            [(OWNER, "q1", NOW), (OTHER_OWNER, "q9", NOW + 5)],
        )

    def test_not_what_waits_for_its_next_try_is_held_or_is_out_of_time(self) -> None:
        later = self.queue(self.notifier, make_trades(2))
        self.queue_store.postpone_delivery(later, until=NOW + 60, try_round=0)
        self.queue(RecordingQueuedNotifier("held"), make_trades(2))
        self.queue_store.record_notifier_failure(
            "held", hold_cause="destination", try_round=0, now=NOW,
        )
        self.queue(RecordingQueuedNotifier("late", keep_unsent_days=1), make_trades(2))
        self.assertEqual(
            [d.notifier_id for d in list_due_notifiers_of_all_owners(self.conn, NOW)], ["late"],
        )
        self.assertEqual(
            sorted(d.notifier_id for d in list_due_notifiers_of_all_owners(self.conn, NOW + 60)),
            ["held", "late", "q1"],
        )
        self.assertEqual(
            sorted(d.notifier_id for d in list_due_notifiers_of_all_owners(self.conn, NOW + DAY_S)),
            ["held", "q1"],
        )

    def test_each_notifier_of_each_owner_is_found_whatever_waits_next_to_it(self) -> None:
        owners = (OWNER, OTHER_OWNER)
        for owner in owners:
            for notifier_id in ("a", "b", "c"):
                notifier = RecordingQueuedNotifier(notifier_id, owner_id=owner)
                # Several deliveries each, so that a notifier is passed over in one step.
                for number in range(3):
                    key = self.queue(notifier, [make_trade(number)], delivery_id=f"d{number}")
                    if notifier_id == "b" or number == 0:
                        # Nothing of "b" is due, and of the others not the oldest one.
                        OwnedTradeQueue(self.conn, owner).postpone_delivery(
                            key, until=NOW + 600, try_round=0,
                        )
        self.clock.advance(5)
        self.queue(RecordingQueuedNotifier("b", owner_id=OTHER_OWNER), [make_trade(9)], delivery_id="late")
        due = list_due_notifiers_of_all_owners(self.conn, NOW + 5)
        self.assertEqual(
            sorted((d.owner_id, d.notifier_id, d.oldest_due_at) for d in due),
            sorted([
                (OWNER, "a", NOW), (OWNER, "c", NOW),
                (OTHER_OWNER, "a", NOW), (OTHER_OWNER, "b", NOW + 5), (OTHER_OWNER, "c", NOW),
            ]),
        )

    def test_nothing_waits(self) -> None:
        self.assertEqual(list_due_notifiers_of_all_owners(self.conn, NOW), [])

    def test_hold_of_another_owners_notifier_with_the_same_id_does_not_count(self) -> None:
        self.queue(self.notifier, make_trades(2))
        OwnedTradeQueue(self.conn, OTHER_OWNER).record_notifier_failure(
            "q1", hold_cause="destination", try_round=0, now=NOW,
        )
        self.assertEqual(len(list_due_notifiers_of_all_owners(self.conn, NOW)), 1)

    def test_notifiers_to_check_include_those_with_nothing_due(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.queue_store.postpone_delivery(key, until=NOW + 600, try_round=0)
        done = self.queue(RecordingQueuedNotifier("done"), make_trades(1))
        self.queue_store.record_part_written(done, 0, now=NOW)
        self.assertEqual(
            [(w.owner_id, w.notifier_id) for w in list_notifiers_to_check_of_all_owners(self.conn)],
            [(OWNER, "q1")],
        )


class TestExpiry(_AllOwnersTestCase):
    def test_delivery_is_ended_when_its_time_is_up_and_not_before(self) -> None:
        key = self.queue(self.notifier, make_trades(30))
        self.queue_store.record_part_written(key, 0, now=NOW)
        self.assertEqual(self._expire(NOW + 7 * DAY_S - 1), 0)
        self.assertEqual(self._expire(NOW + 7 * DAY_S), 1)
        row = self.delivery(key)
        self.assertEqual(
            (row["state"], row["written_trade_count"], row["lost_trade_count"], row["last_error"]),
            ("failed", 25, 5, EXPIRED_ERROR),
        )
        self.assertEqual(
            (row["is_resent_by_engine"], row["is_loss_reported"], row["stored_bytes"]), (0, 0, 0),
        )
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)

    def test_expired_trades_are_no_longer_in_any_file(self) -> None:
        self.queue(self.notifier, make_trades(30))
        (stored,) = self.conn.execute("SELECT trades FROM trade_queue_parts LIMIT 1").fetchone()
        marker = stored[20:60].encode()
        # A connection of its own, as the upkeep thread has: nothing has set
        # it up to overwrite what it deletes.
        with connect() as upkeep_conn:
            expire_deliveries_of_all_owners(
                upkeep_conn, now=NOW + 7 * DAY_S, sending_grace_s=SENDING_GRACE_S,
            )
        self.assertTrue(truncate_write_ahead_file(self.conn))
        for path in self.tmp_dir.iterdir():
            content = path.read_bytes()
            self.assertNotIn(marker, content, path.name)
            self.assertNotIn(RAW_VALUE.encode(), content, path.name)

    def test_works_for_what_nothing_can_read_or_send(self) -> None:
        """Paused, held, postponed, damaged: none of it is looked at."""
        key = self.queue(self.notifier, make_trades(2))
        self.queue_store.record_notifier_failure(
            "q1", hold_cause="destination", try_round=0, now=NOW,
        )
        self.queue_store.postpone_delivery(key, until=NOW + 99 * DAY_S, try_round=0)
        self.conn.execute("UPDATE trade_queue_parts SET trades = 'damaged'")
        self.conn.commit()
        self.assertEqual(self._expire(NOW + 7 * DAY_S), 1)

    def test_part_that_is_being_sent_is_left_for_the_next_pass(self) -> None:
        key = self.queue(self.notifier, make_trades(30))
        expiry = NOW + 7 * DAY_S
        self.queue_store.begin_send(
            key, 0, seen_unanswered_send_count=0, try_round=0, now=expiry - 10,
        )
        self.assertEqual(self._expire(expiry), 0)
        self.assertEqual(self.delivery(key)["state"], "waiting")
        self.assertEqual(self._expire(expiry - 10 + SENDING_GRACE_S - 1), 0)
        # The write succeeds meanwhile: its trades are not recorded as lost.
        self.assertTrue(self.queue_store.record_part_written(key, 0, now=expiry + 20))
        self.assertEqual(self._expire(expiry + 21), 1)
        row = self.delivery(key)
        self.assertEqual((row["written_trade_count"], row["lost_trade_count"]), (25, 5))

    def test_send_that_never_ended_holds_expiry_back_for_two_minutes_only(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        expiry = NOW + 7 * DAY_S
        self.queue_store.begin_send(
            key, 0, seen_unanswered_send_count=0, try_round=0, now=expiry - 10,
        )
        self.assertEqual(self._expire(expiry - 10 + SENDING_GRACE_S), 1)

    def test_delivery_given_more_days_while_expiry_runs_is_kept(self) -> None:
        """The owner saved more days between the look for expired rows and the update."""
        key = self.queue(self.notifier, make_trades(2))

        def give_more_days(statement: str) -> None:
            if statement.startswith("BEGIN IMMEDIATE"):
                with connect() as saving:
                    OwnedTradeQueue(saving, OWNER).apply_keep_unsent_days("q1", 30)

        with connect() as upkeep_conn:
            upkeep_conn.set_trace_callback(give_more_days)
            ended = expire_deliveries_of_all_owners(
                upkeep_conn, now=NOW + 7 * DAY_S, sending_grace_s=SENDING_GRACE_S,
            )
        self.assertEqual(ended, 0)
        self.assertEqual(self.delivery(key)["state"], "waiting")
        self.assertEqual(len(self.parts(key)), 1)

    def test_pass_with_nothing_out_of_time_only_reads(self) -> None:
        """It runs every minute over every owner's rows: it must not take the write lock."""
        self.queue(self.notifier, make_trades(2))
        self.queue(self.others_notifier, make_trades(2))
        statements: list[str] = []
        with connect() as upkeep_conn:
            upkeep_conn.set_trace_callback(statements.append)
            expire_deliveries_of_all_owners(
                upkeep_conn, now=NOW + 7 * DAY_S - 1, sending_grace_s=SENDING_GRACE_S,
            )
        self.assertEqual(
            [s for s in statements if s.startswith(("BEGIN", "UPDATE", "DELETE"))], [],
        )

    def test_no_new_send_begins_for_an_expired_delivery(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.assertFalse(self.queue_store.begin_send(
            key, 0, seen_unanswered_send_count=0, try_round=0, now=NOW + 7 * DAY_S,
        ))

    def test_other_deliveries_are_untouched(self) -> None:
        short = self.queue(RecordingQueuedNotifier("short", keep_unsent_days=1), make_trades(2))
        long = self.queue(self.notifier, make_trades(2))
        others = self.queue(self.others_notifier, make_trades(2))
        self.assertEqual(self._expire(NOW + DAY_S), 1)
        self.assertEqual(self.delivery(short)["state"], "failed")
        self.assertEqual(self.delivery(long)["state"], "waiting")
        self.assertEqual(self.delivery(others, OTHER_OWNER)["state"], "waiting")
        self.assertEqual(self.count_rows("trade_queue_parts"), 2)

    def test_daily_cleanup_spares_waiting_rows_whatever_its_days(self) -> None:
        key = self.queue(RecordingQueuedNotifier("q1", keep_unsent_days=30), make_trades(2))
        deleted = prune_deliveries_of_all_owners(self.conn, days=1, now=NOW + 20 * DAY_S)
        self.assertEqual(deleted, 0)
        self.assertEqual(self.delivery(key)["state"], "waiting")
        self.assertEqual(len(self.parts(key)), 1)

    def test_daily_cleanup_deletes_a_delivery_once_it_ended(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self._expire(NOW + 7 * DAY_S)
        self.assertEqual(
            prune_deliveries_of_all_owners(self.conn, days=1, now=NOW + 9 * DAY_S), 1,
        )


class TestNumbers(_AllOwnersTestCase):
    def test_waiting_trades_and_the_oldest_that_is_due_per_owner(self) -> None:
        key = self.queue(self.notifier, make_trades(30))
        self.queue_store.record_part_written(key, 0, now=NOW)
        self.clock.advance(100)
        self.queue(self.others_notifier, make_trades(7))
        numbers = {n.owner_id: n for n in read_queue_numbers_of_all_owners(self.conn, NOW + 200)}
        self.assertEqual((numbers[OWNER].waiting_trade_count, numbers[OWNER].oldest_due_at), (5, NOW))
        self.assertEqual(
            (numbers[OTHER_OWNER].waiting_trade_count, numbers[OTHER_OWNER].oldest_due_at),
            (7, NOW + 100),
        )

    def test_trades_that_wait_for_their_next_try_are_not_due(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.queue_store.record_failure(
            key, error="HTTP 503", owner_detail="", next_attempt_at=NOW + 3600, try_round=0,
            now=NOW,
        )
        [numbers] = read_queue_numbers_of_all_owners(self.conn, NOW + 600)
        self.assertEqual((numbers.waiting_trade_count, numbers.oldest_due_at), (2, None))

    def test_notifier_held_for_its_owner_to_fix_is_not_due(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.queue_store.record_notifier_failure("q1", hold_cause="code", try_round=0, now=NOW)
        [numbers] = read_queue_numbers_of_all_owners(self.conn, NOW + 30)
        self.assertIsNone(numbers.oldest_due_at)

    def test_notifier_that_was_held_is_due_from_the_end_of_its_hold(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.queue_store.record_notifier_failure("q1", hold_cause="code", try_round=0, now=NOW)
        [numbers] = read_queue_numbers_of_all_owners(self.conn, NOW + 500)
        self.assertEqual(numbers.oldest_due_at, NOW + 60)

    def test_notifier_held_for_a_server_failure_is_still_due(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.queue_store.record_notifier_failure(
            "q1", hold_cause="server", try_round=0, now=NOW + 20,
        )
        [numbers] = read_queue_numbers_of_all_owners(self.conn, NOW + 30)
        self.assertEqual(numbers.oldest_due_at, NOW)

    def test_owner_without_waiting_trades_has_no_numbers(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.queue_store.record_part_written(key, 0, now=NOW)
        self.assertEqual(read_queue_numbers_of_all_owners(self.conn, NOW), [])

    def test_notifiers_with_losses_to_report(self) -> None:
        for notifier in (self.notifier, self.others_notifier):
            self.queue(notifier, make_trades(2))
        quiet = self.queue(RecordingQueuedNotifier("quiet"), make_trades(2))
        self.queue_store.end_delivery(quiet, error="deleted", reports_loss=False, now=NOW)
        self._expire(NOW + 7 * DAY_S)
        self.assertEqual(
            sorted(
                (lossy.owner_id, lossy.notifier_id, lossy.notifier_name)
                for lossy in list_notifiers_with_unreported_losses_of_all_owners(self.conn)
            ),
            [(OWNER, "q1", "Notifier q1"), (OTHER_OWNER, "q9", "Notifier q9")],
        )


class TestCleanup(_AllOwnersTestCase):
    def test_seen_trades_and_code_runs_are_deleted_when_they_are_old(self) -> None:
        self.queue(self.notifier, [make_trade(1)])
        self.clock.advance(10 * DAY_S)
        self.queue(self.notifier, [make_trade(2)], delivery_id="d2")
        for ran_at in (NOW, NOW + 25 * DAY_S):
            OwnedCodeRuns(self.conn, OWNER).record_run(CodeRun(
                notifier_id="q1", ran_at=ran_at, trade_count=1, request_bytes=10, waited_ms=1,
                ran_ms=2, outcome="done",
            ))
        prune_trade_queue_of_all_owners(
            self.conn, seen_trade_days=5, code_run_days=30, code_error_days=30, now=NOW + 30 * DAY_S,
        )
        self.assertEqual(self.count_rows("trade_queue_seen_trades"), 0)
        self.assertEqual(self.count_rows("user_code_runs"), 2)
        prune_trade_queue_of_all_owners(
            self.conn, seen_trade_days=5, code_run_days=30, code_error_days=30, now=NOW + 30 * DAY_S + 1,
        )
        self.assertEqual(
            [run.ran_at for run in OwnedCodeRuns(self.conn, OWNER).list_runs(since=0)],
            [NOW + 25 * DAY_S],
        )

    def test_recent_seen_trades_are_kept(self) -> None:
        self.queue(self.notifier, [make_trade(1)])
        prune_trade_queue_of_all_owners(
            self.conn, seen_trade_days=5, code_run_days=30, code_error_days=30, now=NOW + 5 * DAY_S,
        )
        self.assertEqual(self.count_rows("trade_queue_seen_trades"), 1)

    def test_at_most_so_many_code_runs_per_owner(self) -> None:
        rows = [
            (owner_id, "q1", NOW + number, 1, 10, 1, 2, "done")
            for owner_id, count in ((OWNER, MAX_CODE_RUNS_PER_OWNER + 30), (OTHER_OWNER, 20))
            for number in range(count)
        ]
        self.conn.executemany("INSERT INTO user_code_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        self.conn.commit()
        prune_trade_queue_of_all_owners(
            self.conn, seen_trade_days=5, code_run_days=30, code_error_days=30, now=NOW + 60,
        )
        runs = OwnedCodeRuns(self.conn, OWNER).list_runs(since=0)
        self.assertEqual(len(runs), MAX_CODE_RUNS_PER_OWNER)
        self.assertEqual(runs[0].ran_at, NOW + 30)
        self.assertEqual(len(OwnedCodeRuns(self.conn, OTHER_OWNER).list_runs(since=0)), 20)


class TestKeyChange(_AllOwnersTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.key = self.queue(self.notifier, make_trades(30))
        self.queue_store.record_failure(
            self.key, error="x", owner_detail=OWNER_DETAIL, next_attempt_at=None, try_round=0,
            now=NOW,
        )
        self.both_keys = EncryptionKeys(current=OTHER_KEY, previous=TEST_KEY)

    def _encrypt(self, keys: EncryptionKeys) -> tuple[int, int]:
        result = encrypt_trade_queue_of_all_owners(self.conn, keys, now=NOW + 1)
        self.conn.commit()
        return result.written_count, result.unreadable_part_count

    def test_key_check_sees_the_parts_and_the_error_detail(self) -> None:
        self.assertEqual(find_trade_queue_key_ids_of_all_owners(self.conn), {TEST_KEY.key_id})
        self.conn.execute("UPDATE deliveries SET error_detail = NULL")
        self.assertEqual(find_trade_queue_key_ids_of_all_owners(self.conn), {TEST_KEY.key_id})
        self.conn.execute("DELETE FROM trade_queue_parts")
        self.assertEqual(find_trade_queue_key_ids_of_all_owners(self.conn), set())

    def test_key_check_reads_a_file_without_these_columns(self) -> None:
        self.conn.execute("DROP TABLE trade_queue_parts")
        self.conn.execute("ALTER TABLE deliveries DROP COLUMN error_detail")
        self.assertEqual(find_trade_queue_key_ids_of_all_owners(self.conn), set())

    def test_everything_is_brought_to_the_new_key_and_still_reads(self) -> None:
        self.assertEqual(self._encrypt(self.both_keys), (3, 0))
        self.assertEqual(find_trade_queue_key_ids_of_all_owners(self.conn), {OTHER_KEY.key_id})
        with self.subTest("a second run writes nothing"):
            self.assertEqual(self._encrypt(self.both_keys), (0, 0))

    def test_same_key_writes_nothing(self) -> None:
        self.assertEqual(self._encrypt(EncryptionKeys(current=TEST_KEY)), (0, 0))

    def test_unknown_key_is_refused(self) -> None:
        with self.assertRaises(UnknownKeyError):
            encrypt_trade_queue_of_all_owners(
                self.conn, EncryptionKeys(current=OTHER_KEY), now=NOW,
            )

    def test_part_that_cannot_be_read_is_deleted_and_its_trades_are_lost(self) -> None:
        self.conn.execute(
            "UPDATE trade_queue_parts SET trades = substr(trades, 1, 40) || 'AAAA'"
            " WHERE part_number = 0",
        )
        self.assertEqual(self._encrypt(self.both_keys), (2, 1))
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["lost_trade_count"], row["last_error"]),
            ("waiting", 25, UNREADABLE_ERROR),
        )
        self.assertEqual([part["part_number"] for part in self.parts(self.key)], [1])

    def test_delivery_that_lost_its_last_part_is_ended_and_reported(self) -> None:
        self.conn.execute("UPDATE trade_queue_parts SET trades = 'v1:nokey:damaged'")
        with self.assertRaises(UnknownKeyError):
            self._encrypt(self.both_keys)
        self.conn.rollback()
        self.conn.execute(
            "UPDATE trade_queue_parts SET trades = substr(trades, 1, 40) || 'AAAA'",
        )
        self.assertEqual(self._encrypt(self.both_keys)[1], 2)
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["lost_trade_count"], row["is_loss_reported"], row["is_resent_by_engine"]),
            ("failed", 30, 0, 0),
        )

    def test_error_detail_that_cannot_be_read_is_dropped(self) -> None:
        self.conn.execute(
            "UPDATE deliveries SET error_detail = substr(error_detail, 1, 40) || 'AAAA'",
        )
        self._encrypt(self.both_keys)
        self.assertIsNone(self.delivery(self.key)["error_detail"])
        self.assertEqual(self.delivery(self.key)["state"], "waiting")


class TestNextWaitEnd(_AllOwnersTestCase):
    def test_first_of_every_owner_that_has_trades_waiting(self) -> None:
        self.assertIsNone(find_next_wait_end_of_all_owners(self.conn, NOW))
        self.queue(self.notifier, make_trades(2))
        self.queue(self.others_notifier, make_trades(2))
        for owner_id, notifier_id, until in (
            (OWNER, "q1", NOW + 40), (OTHER_OWNER, "q9", NOW + 20),
            # Nothing waits for this one.
            (OWNER, "idle", NOW + 5),
        ):
            OwnedTradeQueue(self.conn, owner_id).hold_for_wait(
                notifier_id, cause="writes_per_minute", until=until, try_round=0, now=NOW,
            )
        self.assertEqual(find_next_wait_end_of_all_owners(self.conn, NOW), NOW + 20)
        self.assertEqual(find_next_wait_end_of_all_owners(self.conn, NOW + 20), NOW + 40)
        self.assertIsNone(find_next_wait_end_of_all_owners(self.conn, NOW + 40))

    def test_wait_after_a_failure_is_not_one(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.queue_store.record_notifier_failure(
            "q1", hold_cause="destination", try_round=0, now=NOW,
        )
        self.assertIsNone(find_next_wait_end_of_all_owners(self.conn, NOW))
