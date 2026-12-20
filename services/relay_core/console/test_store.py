"""Unit tests for the web console config store."""

import dataclasses
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any

from relay_core.console.store import (
    NotifierRow,
    StoreCorruptError,
    connect,
    delete_expired_sessions,
    delete_notifier,
    delete_session,
    get_notifier,
    get_session,
    insert_notifier,
    insert_session,
    is_seeded,
    list_notifiers,
    seed_notifiers,
    update_notifier,
)

_BASE_ROW = NotifierRow(
    id="n1",
    type="webhook",
    name="Prod hook",
    enabled=True,
    relays=None,
    settings_json='{"url":"https://example.com/hook"}',
    secrets_json='{"secret":"s3cret"}',
    created_at="2026-01-01T00:00:00Z",
    updated_at="2026-01-01T00:00:00Z",
)


def _row(notifier_id: str = "n1", **overrides: Any) -> NotifierRow:
    return dataclasses.replace(_BASE_ROW, id=notifier_id, **overrides)


class _StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "config" / "console.db")


class TestInitDb(_StoreTestCase):
    def test_creates_parent_dir_and_owner_only_file(self) -> None:
        """The file holds plaintext secrets — it must not be group/world readable."""
        with connect(self.db_path):
            pass
        mode = stat.S_IMODE(Path(self.db_path).stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_reopening_is_idempotent(self) -> None:
        with connect(self.db_path) as conn:
            insert_notifier(conn, _row())
        with connect(self.db_path) as conn:
            self.assertEqual(len(list_notifiers(conn)), 1)


class TestNotifiers(_StoreTestCase):
    def test_roundtrip_preserves_every_field(self) -> None:
        row = _row(relays=["ibkr", "kraken"], enabled=False)
        with connect(self.db_path) as conn:
            insert_notifier(conn, row)
        with connect(self.db_path) as conn:
            self.assertEqual(get_notifier(conn, "n1"), row)

    def test_null_scope_means_all_relays(self) -> None:
        with connect(self.db_path) as conn:
            insert_notifier(conn, _row(relays=None))
            stored = get_notifier(conn, "n1")
        self.assertIsNotNone(stored)
        if stored is not None:
            self.assertIsNone(stored.relays)

    def test_list_is_oldest_first(self) -> None:
        with connect(self.db_path) as conn:
            insert_notifier(conn, _row("b", created_at="2026-01-02T00:00:00Z"))
            insert_notifier(conn, _row("a", created_at="2026-01-01T00:00:00Z"))
            insert_notifier(conn, _row("c", created_at="2026-01-02T00:00:00Z"))
            self.assertEqual([r.id for r in list_notifiers(conn)], ["a", "b", "c"])

    def test_get_missing_returns_none(self) -> None:
        with connect(self.db_path) as conn:
            self.assertIsNone(get_notifier(conn, "nope"))

    def test_update_overwrites_mutable_columns_only(self) -> None:
        with connect(self.db_path) as conn:
            insert_notifier(conn, _row())
            changed = _row(
                name="Renamed", enabled=False, relays=["ibkr"],
                created_at="2030-01-01T00:00:00Z", updated_at="2026-02-02T00:00:00Z",
            )
            self.assertTrue(update_notifier(conn, changed))
            stored = get_notifier(conn, "n1")
        self.assertIsNotNone(stored)
        if stored is not None:
            self.assertEqual(stored.name, "Renamed")
            self.assertFalse(stored.enabled)
            self.assertEqual(stored.relays, ["ibkr"])
            self.assertEqual(stored.updated_at, "2026-02-02T00:00:00Z")
            # created_at is not part of an update.
            self.assertEqual(stored.created_at, "2026-01-01T00:00:00Z")

    def test_update_missing_returns_false(self) -> None:
        with connect(self.db_path) as conn:
            self.assertFalse(update_notifier(conn, _row("ghost")))

    def test_delete(self) -> None:
        with connect(self.db_path) as conn:
            insert_notifier(conn, _row())
            self.assertTrue(delete_notifier(conn, "n1"))
            self.assertFalse(delete_notifier(conn, "n1"))
            self.assertEqual(list_notifiers(conn), [])

    def test_writes_are_committed(self) -> None:
        """A second connection sees the write — nothing depends on close()."""
        with connect(self.db_path) as writer:
            insert_notifier(writer, _row())
            with connect(self.db_path) as reader:
                self.assertEqual(len(list_notifiers(reader)), 1)

    def test_corrupt_relay_scope_raises_without_leaking_values(self) -> None:
        with connect(self.db_path) as conn:
            insert_notifier(conn, _row())
            conn.execute("UPDATE notifiers SET relays = 'not json' WHERE id = 'n1'")
            conn.commit()
            with self.assertRaises(StoreCorruptError) as ctx:
                list_notifiers(conn)
        self.assertIn("n1", str(ctx.exception))
        self.assertNotIn("s3cret", str(ctx.exception))

    def test_relay_scope_of_wrong_shape_raises(self) -> None:
        with connect(self.db_path) as conn:
            insert_notifier(conn, _row())
            conn.execute("""UPDATE notifiers SET relays = '{"a": 1}' WHERE id = 'n1'""")
            conn.commit()
            with self.assertRaises(StoreCorruptError):
                get_notifier(conn, "n1")


class TestSeed(_StoreTestCase):
    def test_seed_inserts_rows_and_marks(self) -> None:
        with connect(self.db_path) as conn:
            self.assertFalse(is_seeded(conn))
            self.assertTrue(seed_notifiers(conn, [_row("a"), _row("b")], "2026-01-01T00:00:00Z"))
            self.assertTrue(is_seeded(conn))
            self.assertEqual(len(list_notifiers(conn)), 2)

    def test_empty_seed_still_marks(self) -> None:
        """No env notifiers (dry-run) is a valid import — it must not re-run."""
        with connect(self.db_path) as conn:
            self.assertTrue(seed_notifiers(conn, [], "2026-01-01T00:00:00Z"))
            self.assertTrue(is_seeded(conn))

    def test_second_seed_is_refused_and_writes_nothing(self) -> None:
        with connect(self.db_path) as conn:
            seed_notifiers(conn, [_row("a")], "2026-01-01T00:00:00Z")
        with connect(self.db_path) as conn:
            self.assertFalse(seed_notifiers(conn, [_row("b")], "2026-01-02T00:00:00Z"))
            self.assertEqual([r.id for r in list_notifiers(conn)], ["a"])

    def test_failed_seed_leaves_store_unseeded(self) -> None:
        """Rows and marker are one transaction — a bad row rolls both back."""
        with connect(self.db_path) as conn:
            with self.assertRaises(Exception):  # noqa: B017 — any sqlite integrity error
                seed_notifiers(conn, [_row("dup"), _row("dup")], "2026-01-01T00:00:00Z")
            self.assertFalse(is_seeded(conn))
            self.assertEqual(list_notifiers(conn), [])


class TestSessions(_StoreTestCase):
    def test_insert_and_get(self) -> None:
        with connect(self.db_path) as conn:
            insert_session(conn, token_hash="h1", password_fp="fp", created_at=100, expires_at=200)
            row = get_session(conn, "h1")
        self.assertIsNotNone(row)
        if row is not None:
            self.assertEqual((row.token_hash, row.password_fp, row.expires_at), ("h1", "fp", 200))

    def test_get_unknown_returns_none(self) -> None:
        with connect(self.db_path) as conn:
            self.assertIsNone(get_session(conn, "nope"))

    def test_delete(self) -> None:
        with connect(self.db_path) as conn:
            insert_session(conn, token_hash="h1", password_fp="fp", created_at=100, expires_at=200)
            delete_session(conn, "h1")
            self.assertIsNone(get_session(conn, "h1"))

    def test_delete_expired_keeps_live_sessions(self) -> None:
        with connect(self.db_path) as conn:
            insert_session(conn, token_hash="old", password_fp="fp", created_at=0, expires_at=100)
            insert_session(conn, token_hash="edge", password_fp="fp", created_at=0, expires_at=150)
            insert_session(conn, token_hash="live", password_fp="fp", created_at=0, expires_at=151)
            delete_expired_sessions(conn, now=150)
            self.assertIsNone(get_session(conn, "old"))
            self.assertIsNone(get_session(conn, "edge"))
            self.assertIsNotNone(get_session(conn, "live"))


if __name__ == "__main__":
    unittest.main()
