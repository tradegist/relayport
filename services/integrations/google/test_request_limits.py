"""Unit tests for the limits on what is sent to Google Sheets in a minute."""

import sys
import threading
import unittest

from integrations.google.request_limits import (
    MAX_OTHER_READS,
    MAX_OTHER_READS_PER_ACCOUNT,
    MAX_OTHER_READS_PER_OWNER,
    MAX_WRITES,
    MAX_WRITES_PER_ACCOUNT,
    CountedWritePlace,
    DeploymentTotal,
    RequestLimitError,
    RequestLimits,
)
from relay_core.owner_id import OwnerId


def _owners(count: int) -> list[OwnerId]:
    return [OwnerId(f"owner-{number}") for number in range(count)]


class _LimitsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1000.0
        self.totals_reached: list[DeploymentTotal] = []
        self.limits = RequestLimits(
            monotonic=lambda: self.now, on_total_reached=self.totals_reached.append,
        )
        self.with_notifier: set[OwnerId] = set()
        # Every owner has Google accounts of their own unless a test says otherwise.
        self.owners_of_account: dict[str, set[OwnerId]] = {}

    def take(self, owner_id: OwnerId, account: str | None = None) -> CountedWritePlace:
        account = account or f"account of {owner_id}"
        return self.limits.take_write(
            owner_id, account,
            owner_ids_with_notifier=self.with_notifier,
            owner_ids_of_account=self.owners_of_account.get(account, {owner_id}),
        )

    def write(self, owner_id: OwnerId, account: str | None = None) -> None:
        place = self.take(owner_id, account)
        place.mark_used()
        place.release()

    def write_until_refused(self, owner_id: OwnerId, account: str | None = None) -> int:
        for count in range(MAX_WRITES + 1):
            try:
                self.write(owner_id, account)
            except RequestLimitError:
                return count
        raise AssertionError("No limit stopped the writes")

    def write_with_many_accounts(self, owner_id: OwnerId) -> int:
        """Write until the limit of the deployment stops it, not the one of an account."""
        return sum(
            self.write_until_refused(owner_id, f"account {number} of {owner_id}")
            for number in range(MAX_WRITES // MAX_WRITES_PER_ACCOUNT + 1)
        )


class TestTotal(_LimitsTestCase):
    def test_exact_edge_with_1_10_and_50_users(self) -> None:
        for user_count, most_for_one in ((1, 250), (10, 205), (50, 5)):
            with self.subTest(user_count=user_count):
                self.setUp()
                busy, *quiet = _owners(user_count)
                self.with_notifier = {busy, *quiet}
                self.assertEqual(self.write_with_many_accounts(busy), most_for_one)
                for owner_id in quiet:
                    for _ in range(5):
                        self.write(owner_id)
                self.assertEqual(set(self.totals_reached), set() if user_count > 1 else {"writes"})
                with self.assertRaises(RequestLimitError):
                    self.write(busy, "one more account")

    def test_more_users_than_the_total_allows_share_a_smaller_guarantee(self) -> None:
        busy, *quiet = _owners(60)
        self.with_notifier = {busy, *quiet}
        # 4 each make 240, so 10 are shared.
        self.assertEqual(self.write_with_many_accounts(busy), 14)
        for owner_id in quiet:
            for _ in range(4):
                self.write(owner_id)
        with self.assertRaises(RequestLimitError):
            self.write(quiet[0])

    def test_user_who_joins_within_the_minute_never_passes_the_total(self) -> None:
        first, second = _owners(2)
        self.with_notifier = {first}
        self.assertEqual(self.write_with_many_accounts(first), MAX_WRITES)
        self.with_notifier = {first, second}
        with self.assertRaises(RequestLimitError) as raised:
            self.write(second)
        self.now += raised.exception.wait_s
        for _ in range(5):
            self.write(second)

    def test_user_who_joins_gets_the_guarantee_while_there_is_room(self) -> None:
        first, second = _owners(2)
        self.with_notifier = {first, second}
        self.assertEqual(self.write_with_many_accounts(first), 245)
        for _ in range(5):
            self.write(second)

    def test_user_who_leaves_makes_room_and_keeps_counting(self) -> None:
        first, second = _owners(2)
        self.with_notifier = {first, second}
        for _ in range(3):
            self.write(second)
        self.with_notifier = {first}
        self.assertEqual(self.write_with_many_accounts(first), MAX_WRITES - 3)

    def test_user_without_an_enabled_notifier_gets_the_shared_writes(self) -> None:
        newcomer, *others = _owners(50)
        self.with_notifier = set(others)
        # 49 users have 5 each: 5 are shared.
        self.assertEqual(self.write_until_refused(newcomer), 5)

    def test_user_without_an_enabled_notifier_can_write_when_nothing_is_shared(self) -> None:
        """A test row before the first save, or with the only notifier paused."""
        newcomer, *others = _owners(51)
        self.with_notifier = set(others)
        # 50 users have 5 each. One more would leave 4 to each: the newcomer has those.
        self.assertEqual(self.write_until_refused(newcomer), 4)
        # The others still have their own.
        self.assertEqual(self.write_until_refused(others[0]), 5)

    def test_part_of_a_user_without_a_notifier_never_passes_the_total(self) -> None:
        newcomer, *others = _owners(51)
        self.with_notifier = set(others)
        for owner_id in others:
            self.assertEqual(self.write_until_refused(owner_id), 5)
        with self.assertRaises(RequestLimitError):
            self.write(newcomer)


class TestGoogleAccount(_LimitsTestCase):
    def test_user_alone_is_stopped_by_the_limit_of_the_account(self) -> None:
        (owner_id,) = _owners(1)
        self.with_notifier = {owner_id}
        self.assertEqual(self.write_until_refused(owner_id), MAX_WRITES_PER_ACCOUNT)
        self.assertEqual(self.totals_reached, [])

    def test_two_users_of_one_account_cannot_shut_each_other_out(self) -> None:
        first, second = _owners(2)
        self.with_notifier = {first, second}
        self.owners_of_account["shared"] = {first, second}
        self.assertEqual(self.write_until_refused(first, "shared"), 45)
        self.assertEqual(self.write_until_refused(second, "shared"), 5)

    def test_account_shared_by_more_than_ten_users(self) -> None:
        owners = _owners(12)
        self.with_notifier = set(owners)
        self.owners_of_account["shared"] = set(owners)
        # 4 each make 48, so 2 are shared.
        self.assertEqual(self.write_until_refused(owners[0], "shared"), 6)
        for owner_id in owners[1:]:
            self.assertEqual(self.write_until_refused(owner_id, "shared"), 4)


class TestMinute(_LimitsTestCase):
    def setUp(self) -> None:
        super().setUp()
        (self.owner_id,) = _owners(1)
        self.with_notifier = {self.owner_id}

    def test_write_counts_for_60_seconds_after_its_last_request(self) -> None:
        place = self.take(self.owner_id)
        place.mark_used()
        self.now += 100
        place.release()
        for _ in range(MAX_WRITES_PER_ACCOUNT - 1):
            self.write(self.owner_id)
        self.now += 59.9
        with self.assertRaises(RequestLimitError):
            self.write(self.owner_id)
        self.now += 0.1
        self.write(self.owner_id)

    def test_wait_says_when_the_first_write_no_longer_counts(self) -> None:
        self.write(self.owner_id)
        self.now += 20
        for _ in range(MAX_WRITES_PER_ACCOUNT - 1):
            self.write(self.owner_id)
        with self.assertRaises(RequestLimitError) as raised:
            self.write(self.owner_id)
        self.assertAlmostEqual(raised.exception.wait_s, 40.0)

    def test_place_that_was_not_used_is_given_back(self) -> None:
        for _ in range(MAX_WRITES_PER_ACCOUNT + 1):
            self.take(self.owner_id).release()

    def test_place_that_is_held_counts(self) -> None:
        places = [self.take(self.owner_id) for _ in range(MAX_WRITES_PER_ACCOUNT)]
        self.now += 3600
        with self.assertRaises(RequestLimitError) as raised:
            self.take(self.owner_id)
        self.assertEqual(raised.exception.wait_s, 1.0)
        places[0].release()
        self.take(self.owner_id)


class TestOtherReads(_LimitsTestCase):
    def _read_until_refused(self, owner_id: OwnerId, account: str) -> int:
        for count in range(MAX_OTHER_READS + 1):
            try:
                self.limits.take_other_read(owner_id, account)
            except RequestLimitError:
                return count
        raise AssertionError("No limit stopped the reads")

    def test_limit_of_an_account_then_the_total(self) -> None:
        owners = _owners(6)
        counts = [self._read_until_refused(owner_id, owner_id) for owner_id in owners]
        self.assertEqual(counts, [MAX_OTHER_READS_PER_ACCOUNT] * 5 + [0])
        self.assertEqual(set(self.totals_reached), {"other_reads"})
        self.now += 60
        self.limits.take_other_read(owners[0], owners[0])

    def test_accounts_of_one_user_together_get_no_more_than_one_account(self) -> None:
        """A user with several Google accounts must not take the reads of everybody."""
        hoarder, another, third = _owners(3)
        counts = [self._read_until_refused(hoarder, f"account {number}") for number in range(3)]
        self.assertEqual(counts, [MAX_OTHER_READS_PER_OWNER, 0, 0])
        self.assertEqual(self.totals_reached, [])
        self._read_until_refused(another, "accounts of another")
        self.limits.take_other_read(third, "account of a third")
        # The wait is for that user's own reads.
        with self.assertRaises(RequestLimitError) as refused:
            self.limits.take_other_read(hoarder, "account 4")
        self.assertEqual(refused.exception.wait_s, 60)

    def test_reads_take_nothing_from_the_writes(self) -> None:
        (owner_id,) = _owners(1)
        self.with_notifier = {owner_id}
        self._read_until_refused(owner_id, f"account of {owner_id}")
        self.assertEqual(self.write_until_refused(owner_id), MAX_WRITES_PER_ACCOUNT)


class TestThreads(_LimitsTestCase):
    def test_many_threads_never_pass_a_limit(self) -> None:
        # The threads change places as often as they can.
        self.addCleanup(sys.setswitchinterval, sys.getswitchinterval())
        sys.setswitchinterval(1e-6)
        owners = _owners(10)
        self.with_notifier = set(owners)
        written: list[OwnerId] = []
        start = threading.Barrier(20)

        def write_all(owner_id: OwnerId, thread_number: int) -> None:
            start.wait()
            for number in range(100):
                try:
                    self.write(owner_id, f"{owner_id} {thread_number} {number % 3}")
                except RequestLimitError:
                    continue
                written.append(owner_id)

        threads = [
            threading.Thread(target=write_all, args=(owners[number % 10], number))
            for number in range(20)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(written), MAX_WRITES)
        for owner_id in owners:
            self.assertGreaterEqual(written.count(owner_id), 5)
