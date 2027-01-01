"""Unit tests for the notifiers table of the console db."""

import dataclasses
import sqlite3
import unittest
from pathlib import Path
from typing import Any

from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import (
    NotifierRow,
    OwnedNotifiers,
    RelayPortPause,
    StoreCorruptError,
    is_seeded,
    seed_notifiers,
)
from relay_core.console_db.test_support import ADMIN_OWNER_ID, USER_OWNER_ID, StoreTestCase

_BASE_ROW = NotifierRow(
    id="n1",
    owner_id=ADMIN_OWNER_ID,
    type="webhook",
    name="Prod hook",
    enabled=True,
    relays=None,
    settings_json='{"url":"https://example.com/hook"}',
    secrets_json='{"secret":"s3cret"}',
    created_at="2026-01-01T00:00:00Z",
    updated_at="2026-01-01T00:00:00Z",
    turned_on_at=None, relayport_pause=None,
)

_PAUSE = RelayPortPause(paused_at="2027-01-07T14:20:00Z", after_days=7)


def _row(notifier_id: str = "n1", **overrides: Any) -> NotifierRow:
    return dataclasses.replace(_BASE_ROW, id=notifier_id, **overrides)


def _admins(conn: sqlite3.Connection) -> OwnedNotifiers:
    return OwnedNotifiers(conn, ADMIN_OWNER_ID)


def _users(conn: sqlite3.Connection) -> OwnedNotifiers:
    return OwnedNotifiers(conn, USER_OWNER_ID)


class TestNotifiers(StoreTestCase):
    def test_roundtrip_preserves_every_field(self) -> None:
        row = _row(
            relays=["ibkr", "kraken"], enabled=False, turned_on_at="2026-01-02T00:00:00Z",
            relayport_pause=_PAUSE,
        )
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(row)
        with connect(self.db_path) as conn:
            self.assertEqual(_admins(conn).get_notifier("n1"), row)

    def test_pause_by_relayport_changes_nothing_else(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row(turned_on_at="2026-01-02T00:00:00Z"))
            self.assertTrue(_admins(conn).pause_without_commit("n1", _PAUSE))
            conn.commit()
            self.assertEqual(_admins(conn).get_notifier("n1"), _row(
                turned_on_at="2026-01-02T00:00:00Z", enabled=False, relayport_pause=_PAUSE,
            ))

    def test_only_a_notifier_that_is_on_is_paused_by_relayport(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row(enabled=False))
            self.assertFalse(_admins(conn).pause_without_commit("n1", _PAUSE))
            self.assertFalse(_admins(conn).pause_without_commit("ghost", _PAUSE))
            conn.commit()
            self.assertEqual(_admins(conn).get_notifier("n1"), _row(enabled=False))

    def test_pause_by_relayport_is_the_callers_to_commit(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row())
            _admins(conn).pause_without_commit("n1", _PAUSE)
            conn.rollback()
            self.assertEqual(_admins(conn).get_notifier("n1"), _row())

    def test_null_scope_means_all_relays(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row(relays=None))
            stored = _admins(conn).get_notifier("n1")
        self.assertIsNotNone(stored)
        if stored is not None:
            self.assertIsNone(stored.relays)

    def test_list_is_oldest_first(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row("b", created_at="2026-01-02T00:00:00Z"))
            _admins(conn).insert_notifier(_row("a", created_at="2026-01-01T00:00:00Z"))
            _admins(conn).insert_notifier(_row("c", created_at="2026-01-02T00:00:00Z"))
            self.assertEqual([r.id for r in _admins(conn).list_notifiers()], ["a", "b", "c"])

    def test_list_of_one_type_is_oldest_first_and_of_that_type_and_owner_only(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row(
                "b", type="google_sheet", created_at="2026-01-02T00:00:00Z",
            ))
            _admins(conn).insert_notifier(_row("w", created_at="2026-01-01T00:00:00Z"))
            _admins(conn).insert_notifier(_row(
                "a", type="google_sheet", created_at="2026-01-01T00:00:00Z",
            ))
            _users(conn).insert_notifier(_row("u", owner_id=USER_OWNER_ID, type="google_sheet"))
            self.assertEqual(
                [r.id for r in _admins(conn).list_notifiers_of_type("google_sheet")], ["a", "b"],
            )
            self.assertEqual([r.id for r in _admins(conn).list_notifiers_of_type("webhook")], ["w"])
            self.assertEqual(_admins(conn).list_notifiers_of_type("no_such_type"), [])

    def test_list_of_one_type_does_not_read_a_damaged_notifier_of_another(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row("w"))
            _admins(conn).insert_notifier(_row("s", type="google_sheet"))
            conn.execute("UPDATE notifiers SET secrets = 'damaged' WHERE id = 'w'")
            conn.commit()
            self.assertEqual(
                [r.id for r in _admins(conn).list_notifiers_of_type("google_sheet")], ["s"],
            )
            with self.assertRaises(StoreCorruptError):
                _admins(conn).list_notifiers_of_type("webhook")

    def test_get_missing_returns_none(self) -> None:
        with connect(self.db_path) as conn:
            self.assertIsNone(_admins(conn).get_notifier("nope"))

    def test_update_overwrites_mutable_columns_only(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row())
            changed = _row(
                name="Renamed", enabled=False, relays=["ibkr"],
                created_at="2030-01-01T00:00:00Z", updated_at="2026-02-02T00:00:00Z",
                turned_on_at="2026-02-02T00:00:00Z", relayport_pause=_PAUSE,
            )
            self.assertTrue(_admins(conn).update_notifier(changed))
            stored = _admins(conn).get_notifier("n1")
        self.assertIsNotNone(stored)
        if stored is not None:
            self.assertEqual(stored.name, "Renamed")
            self.assertFalse(stored.enabled)
            self.assertEqual(stored.relays, ["ibkr"])
            self.assertEqual(stored.updated_at, "2026-02-02T00:00:00Z")
            self.assertEqual(
                (stored.turned_on_at, stored.relayport_pause), ("2026-02-02T00:00:00Z", _PAUSE),
            )
            # created_at is not part of an update.
            self.assertEqual(stored.created_at, "2026-01-01T00:00:00Z")

    def test_update_missing_returns_false(self) -> None:
        with connect(self.db_path) as conn:
            self.assertFalse(_admins(conn).update_notifier(_row("ghost")))

    def test_delete(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row())
            self.assertTrue(_admins(conn).delete_notifier("n1"))
            self.assertFalse(_admins(conn).delete_notifier("n1"))
            self.assertEqual(_admins(conn).list_notifiers(), [])

    def test_writes_are_committed(self) -> None:
        """A second connection sees the write — nothing depends on close()."""
        with connect(self.db_path) as writer:
            _admins(writer).insert_notifier(_row())
            with connect(self.db_path) as reader:
                self.assertEqual(len(_admins(reader).list_notifiers()), 1)

    def test_corrupt_relay_scope_raises_without_leaking_values(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row())
            conn.execute("UPDATE notifiers SET relays = 'not json' WHERE id = 'n1'")
            conn.commit()
            with self.assertRaises(StoreCorruptError) as ctx:
                _admins(conn).list_notifiers()
        self.assertIn("n1", str(ctx.exception))
        self.assertNotIn("s3cret", str(ctx.exception))

    def test_relay_scope_of_wrong_shape_raises(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row())
            conn.execute("""UPDATE notifiers SET relays = '{"a": 1}' WHERE id = 'n1'""")
            conn.commit()
            with self.assertRaises(StoreCorruptError):
                _admins(conn).get_notifier("n1")


class TestNotifiersOfAnotherOwner(StoreTestCase):
    """Another owner's notifier is not found, exactly like one that does not exist."""

    def setUp(self) -> None:
        super().setUp()
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row("admins"))
            _users(conn).insert_notifier(
                _row("users", owner_id=USER_OWNER_ID),
            )

    def test_list_holds_the_owners_notifiers_only(self) -> None:
        with connect(self.db_path) as conn:
            self.assertEqual(
                [r.id for r in _admins(conn).list_notifiers()], ["admins"],
            )
            self.assertEqual(
                [r.id for r in _users(conn).list_notifiers()], ["users"],
            )

    def test_get_does_not_find_it(self) -> None:
        with connect(self.db_path) as conn:
            self.assertIsNone(_users(conn).get_notifier("admins"))

    def test_update_changes_nothing(self) -> None:
        with connect(self.db_path) as conn:
            stolen = _row("admins", owner_id=USER_OWNER_ID, name="Taken over")
            self.assertFalse(_users(conn).update_notifier(stolen))
            kept = _admins(conn).get_notifier("admins")
        self.assertEqual(kept, _row("admins"))

    def test_pause_by_relayport_changes_nothing(self) -> None:
        with connect(self.db_path) as conn:
            self.assertFalse(_users(conn).pause_without_commit("admins", _PAUSE))
            conn.commit()
            self.assertEqual(_admins(conn).get_notifier("admins"), _row("admins"))

    def test_delete_removes_nothing(self) -> None:
        with connect(self.db_path) as conn:
            self.assertFalse(_users(conn).delete_notifier("admins"))
            self.assertIsNotNone(_admins(conn).get_notifier("admins"))

    def test_a_row_of_another_owner_cannot_be_written_through_the_store(self) -> None:
        """The owner written is the store's, and a row that says otherwise is refused."""
        with connect(self.db_path) as conn:
            admins = _admins(conn)
            with self.assertRaises(RuntimeError):
                admins.insert_notifier(_row("new", owner_id=USER_OWNER_ID))
            with self.assertRaises(RuntimeError):
                admins.update_notifier(_row("admins", owner_id=USER_OWNER_ID))
            self.assertEqual([r.id for r in admins.list_notifiers()], ["admins"])

    def test_rows_read_back_carry_their_owner(self) -> None:
        with connect(self.db_path) as conn:
            row = _users(conn).get_notifier("users")
        self.assertIsNotNone(row)
        if row is not None:
            self.assertEqual(row.owner_id, USER_OWNER_ID)


class TestSettingsAndSecretsAreEncrypted(StoreTestCase):
    def test_file_holds_neither_in_plaintext(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row())
            _admins(conn).update_notifier(_row(secrets_json='{"secret":"rotated-s3cret"}'))
            for path in Path(self.db_path).parent.iterdir():
                content = path.read_bytes()
                self.assertNotIn(b"s3cret", content, path.name)
                self.assertNotIn(b"example.com", content, path.name)

    def test_repr_of_a_row_shows_neither(self) -> None:
        self.assertNotIn("s3cret", repr(_row()))
        self.assertNotIn("example.com", repr(_row()))

    def _assert_unreadable(self, owner_notifiers: OwnedNotifiers, notifier_id: str) -> None:
        with self.assertRaises(StoreCorruptError) as ctx:
            owner_notifiers.get_notifier(notifier_id)
        self.assertIn(f"Notifier {notifier_id}: stored", str(ctx.exception))
        self.assertNotIn("s3cret", str(ctx.exception))

    def test_value_moved_to_another_owners_row_is_refused(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row())
            _users(conn).insert_notifier(_row("n2", owner_id=USER_OWNER_ID))
            conn.execute(
                "UPDATE notifiers SET secrets = (SELECT secrets FROM notifiers WHERE id = 'n1')"
                " WHERE id = 'n2'",
            )
            self._assert_unreadable(_users(conn), "n2")

    def test_row_given_to_another_owner_is_refused(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row())
            conn.execute("UPDATE notifiers SET owner_id = ?", (USER_OWNER_ID,))
            self._assert_unreadable(_users(conn), "n1")

    def test_value_moved_to_another_column_or_notifier_is_refused(self) -> None:
        for statement in (
            "UPDATE notifiers SET settings = secrets WHERE id = 'n2'",
            "UPDATE notifiers SET secrets = (SELECT secrets FROM notifiers WHERE id = 'n1')"
            " WHERE id = 'n2'",
        ):
            with self.subTest(statement=statement), connect(self.db_path) as conn:
                conn.execute("DELETE FROM notifiers")
                _admins(conn).insert_notifier(_row())
                _admins(conn).insert_notifier(_row("n2"))
                conn.execute(statement)
                self._assert_unreadable(_admins(conn), "n2")

    def test_plaintext_value_is_refused(self) -> None:
        with connect(self.db_path) as conn:
            _admins(conn).insert_notifier(_row())
            conn.execute("UPDATE notifiers SET secrets = ?", (_BASE_ROW.secrets_json,))
            self._assert_unreadable(_admins(conn), "n1")


class TestSeed(StoreTestCase):
    def test_seed_inserts_rows_and_marks(self) -> None:
        with connect(self.db_path) as conn:
            self.assertFalse(is_seeded(conn))
            self.assertTrue(seed_notifiers(conn, ADMIN_OWNER_ID, [_row("a"), _row("b")], "2026-01-01T00:00:00Z"))
            self.assertTrue(is_seeded(conn))
            self.assertEqual(len(_admins(conn).list_notifiers()), 2)
            self.assertEqual(_users(conn).list_notifiers(), [])

    def test_empty_seed_still_marks(self) -> None:
        """No env notifiers (dry-run) is a valid import — it must not re-run."""
        with connect(self.db_path) as conn:
            self.assertTrue(seed_notifiers(conn, ADMIN_OWNER_ID, [], "2026-01-01T00:00:00Z"))
            self.assertTrue(is_seeded(conn))

    def test_second_seed_is_refused_and_writes_nothing(self) -> None:
        with connect(self.db_path) as conn:
            seed_notifiers(conn, ADMIN_OWNER_ID, [_row("a")], "2026-01-01T00:00:00Z")
        with connect(self.db_path) as conn:
            self.assertFalse(seed_notifiers(conn, ADMIN_OWNER_ID, [_row("b")], "2026-01-02T00:00:00Z"))
            self.assertEqual([r.id for r in _admins(conn).list_notifiers()], ["a"])

    def test_failed_seed_leaves_store_unseeded(self) -> None:
        """Rows and marker are one transaction — a bad row rolls both back."""
        with connect(self.db_path) as conn:
            with self.assertRaises(Exception):  # noqa: B017 — any sqlite integrity error
                seed_notifiers(conn, ADMIN_OWNER_ID, [_row("dup"), _row("dup")], "2026-01-01T00:00:00Z")
            self.assertFalse(is_seeded(conn))
            self.assertEqual(_admins(conn).list_notifiers(), [])


if __name__ == "__main__":
    unittest.main()
