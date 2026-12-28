"""Unit tests for the jobs that go through every owner's delivery rows."""

import tempfile
import unittest
from pathlib import Path

from relay_core.deliveries.all_owners import (
    encrypt_payloads_of_all_owners,
    list_due_retries_of_all_owners,
    prune_deliveries_of_all_owners,
)
from relay_core.deliveries.store import DeliveryKey, OwnedDeliveries, connect
from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

_IBKR = RelayId("ibkr")

_OWNER = OwnerId("a" * 32)
_OTHER_OWNER = OwnerId("b" * 32)

_NOW = 1_800_000_000


def _key(delivery_id: str, notifier_id: str = "n1") -> DeliveryKey:
    return DeliveryKey(relay_id=_IBKR, delivery_id=delivery_id, notifier_id=notifier_id)


class _AllOwnersTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        context = connect(str(Path(tmp.name) / "deliveries.sqlite"))
        self.conn = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def _record_retrying(
        self,
        delivery_id: str,
        *,
        owner_id: OwnerId = _OWNER,
        now: int = _NOW,
        next_attempt_at: int = _NOW + 60,
        has_debug_override: bool = False,
    ) -> None:
        OwnedDeliveries(self.conn, owner_id).record_send_outcome(
            _key(delivery_id), notifier_name="Prod hook", state="retrying", attempts=1,
            error="HTTP 503", now=now, payload_json='{"p":1}', next_attempt_at=next_attempt_at,
            has_debug_override=has_debug_override,
        )

    def _record_final(
        self, delivery_id: str, *, state: str, owner_id: OwnerId = _OWNER, now: int = _NOW,
    ) -> None:
        deliveries = OwnedDeliveries(self.conn, owner_id)
        if state == "delivered":
            deliveries.record_send_outcome(
                _key(delivery_id), notifier_name="Prod hook", state="delivered", attempts=1,
                error=None, now=now,
            )
        else:
            deliveries.record_send_outcome(
                _key(delivery_id), notifier_name="Prod hook", state="failed", attempts=1,
                error="HTTP 400", now=now,
            )


class TestListDueRetriesOfAllOwners(_AllOwnersTestCase):
    def test_only_due_retrying_rows_are_listed_oldest_first(self) -> None:
        self._record_retrying("late", now=_NOW + 10, next_attempt_at=_NOW + 50)
        self._record_retrying("early", now=_NOW, next_attempt_at=_NOW + 60)
        self._record_retrying("future", now=_NOW, next_attempt_at=_NOW + 3600)
        self._record_final("done", state="delivered")
        self._record_final("lost", state="failed")

        due = list_due_retries_of_all_owners(self.conn, _NOW + 60)
        self.assertEqual([d.key.delivery_id for d in due], ["early", "late"])
        first = due[0]
        self.assertEqual(first.retry_count, 0)
        self.assertEqual(first.key, _key("early"))
        self.assertEqual(first.notifier_name, "Prod hook")
        self.assertFalse(first.has_debug_override)

    def test_rows_of_every_owner_are_listed_each_with_its_owner(self) -> None:
        """The worker handles a row for the owner it names, and nobody else."""
        self._record_retrying("d1", owner_id=_OWNER)
        self._record_retrying("d1", owner_id=_OTHER_OWNER, now=_NOW + 1)
        due = list_due_retries_of_all_owners(self.conn, _NOW + 60)
        self.assertEqual([d.owner_id for d in due], [_OWNER, _OTHER_OWNER])

    def test_due_retry_says_whether_it_was_queued_for_the_debug_inbox(self) -> None:
        self._record_retrying("d1", has_debug_override=True)
        [due] = list_due_retries_of_all_owners(self.conn, _NOW + 60)
        self.assertTrue(due.has_debug_override)

    def test_a_retry_that_was_resolved_is_no_longer_listed(self) -> None:
        self._record_retrying("d1")
        OwnedDeliveries(self.conn, _OWNER).record_retry_outcome(
            _key("d1"), state="delivered", was_sent=True, error=None, now=_NOW + 60,
        )
        self.assertEqual(list_due_retries_of_all_owners(self.conn, _NOW + 10_000), [])


class TestPruneDeliveriesOfAllOwners(_AllOwnersTestCase):
    def test_deletes_old_rows_of_every_owner_but_never_a_retrying_one(self) -> None:
        old = _NOW - 31 * 86400
        self._record_final("old-done", state="delivered", now=old)
        self._record_final("old-failed", state="failed", now=old, owner_id=_OTHER_OWNER)
        self._record_retrying("old-retrying", now=old)
        self._record_final("recent", state="delivered", now=_NOW - 86400)

        deleted = prune_deliveries_of_all_owners(self.conn, days=30, now=_NOW)

        self.assertEqual(deleted, 2)
        remaining = {
            row[0] for row in self.conn.execute("SELECT delivery_id FROM deliveries")
        }
        self.assertEqual(remaining, {"old-retrying", "recent"})


class TestEncryptPayloadsOfAllOwners(_AllOwnersTestCase):
    def setUp(self) -> None:
        super().setUp()
        for owner_id in (_OWNER, _OTHER_OWNER):
            self._record_retrying("d1", owner_id=owner_id)

    def _change_key(self) -> list[OwnerId]:
        """Encrypt with the new key. Returns the owners of the unreadable rows."""
        result = encrypt_payloads_of_all_owners(self.conn, EncryptionKeys(OTHER_KEY, TEST_KEY))
        self.assertEqual(result.written_count + len(result.unreadable), 2)
        return [retry.owner_id for retry in result.unreadable]

    def test_unreadable_payload_is_reported_and_the_others_are_encrypted(self) -> None:
        self.conn.execute(
            "UPDATE deliveries SET payload ="
            " (SELECT payload FROM deliveries WHERE owner_id = ?) WHERE owner_id = ?",
            (_OWNER, _OTHER_OWNER),
        )
        self.assertEqual(self._change_key(), [_OTHER_OWNER])

    def test_plaintext_is_unreadable(self) -> None:
        self.conn.execute(
            "UPDATE deliveries SET payload = '{}' WHERE owner_id = ?", (_OTHER_OWNER,),
        )
        self.assertEqual(self._change_key(), [_OTHER_OWNER])


if __name__ == "__main__":
    unittest.main()
