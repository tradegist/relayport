"""Unit tests for making the console db from a file without a schema version."""

import hashlib
import sqlite3
import stat
from pathlib import Path

from relay_core.console_db.all_owners import encrypt_notifiers_of_all_owners
from relay_core.console_db.connection import SCHEMA_VERSION, connect
from relay_core.console_db.migration import (
    adopt_legacy_notifiers,
    console_db_upgrade_steps,
    copy_legacy_console_db,
)
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers, StoreCorruptError
from relay_core.console_db.settings import get_legacy_console_db_path
from relay_core.console_db.test_support import (
    ADMIN_ID,
    ADMIN_OWNER_ID,
    USER_OWNER_ID,
    StoreTestCase,
    count_sessions,
    save_test_admin,
)
from relay_core.console_db.users import get_admin
from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.owner_id import OwnerId
from relay_core.versioned_db import SchemaVersionError

_KEYS = EncryptionKeys(TEST_KEY)

_NOTIFIERS_TABLE = (
    "CREATE TABLE notifiers (id TEXT PRIMARY KEY, type TEXT NOT NULL, name TEXT NOT NULL,"
    " enabled INTEGER NOT NULL, relays TEXT, settings TEXT NOT NULL, secrets TEXT NOT NULL,"
    " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
)
_NOTIFIER_ROWS = (
    "INSERT INTO notifiers VALUES"
    " ('n1', 'webhook', 'Prod hook', 1, NULL, '{\"url\":\"https://example.com/a\"}',"
    "  '{\"secret\":\"s3cret-one\"}', '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z'),"
    " ('n2', 'webhook', 'Kraken only', 0, '[\"kraken\"]', '{\"url\":\"https://example.com/b\"}',"
    "  '{\"secret\":\"s3cret-two\"}', '2026-01-03T00:00:00Z', '2026-01-03T00:00:00Z')"
)
_META_TABLE = "CREATE TABLE console_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


class _LegacyFileTestCase(StoreTestCase):
    """A ``console.db`` sits where the console db is looked for."""

    def setUp(self) -> None:
        super().setUp()
        self.legacy_path = get_legacy_console_db_path(self.db_path)
        self.legacy_path.parent.mkdir(parents=True)

    def _create_legacy(self, *statements: str) -> None:
        conn = sqlite3.connect(str(self.legacy_path))
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        conn.close()

    def _create_legacy_with_one_shared_password(self) -> None:
        """Notifiers, the env-import marker, and sessions keyed on ``password_fp``."""
        self._create_legacy(
            _META_TABLE,
            "INSERT INTO console_meta VALUES ('notifiers_seeded_at', '2026-01-01T00:00:00Z')",
            _NOTIFIERS_TABLE,
            _NOTIFIER_ROWS,
            "CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, password_fp TEXT NOT NULL,"
            " created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)",
            "INSERT INTO sessions VALUES ('old-hash', 'old-fp', 0, 9999999999)",
        )

    def _create_legacy_with_users(self) -> None:
        """Notifiers without an owner, next to a users table that has the admin."""
        self._create_legacy(
            _META_TABLE,
            _NOTIFIERS_TABLE,
            _NOTIFIER_ROWS,
            "CREATE TABLE users (id TEXT PRIMARY KEY, sign_in_name TEXT NOT NULL UNIQUE,"
            " password_hash TEXT NOT NULL, is_admin INTEGER NOT NULL,"
            " created_at INTEGER NOT NULL, password_changed_at INTEGER NOT NULL,"
            " last_sign_in_at INTEGER)",
            f"INSERT INTO users VALUES ('{ADMIN_ID}', 'admin', 'hash-1', 1, 100, 100, 150)",
            "CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL,"
            " created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)",
            f"INSERT INTO sessions VALUES ('live-hash', '{ADMIN_ID}', 100, 9999999999)",
        )


class TestCopyLegacyConsoleDb(_LegacyFileTestCase):
    def test_copy_opens_as_a_console_db_of_this_version(self) -> None:
        self._create_legacy_with_one_shared_password()
        self.assertTrue(copy_legacy_console_db(_KEYS, self.db_path))
        with connect(self.db_path) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(
                _table_names(conn),
                {"console_meta", "notifiers", "users", "sessions", "legacy_notifiers"},
            )

    def test_notifiers_without_an_owner_wait_and_belong_to_nobody(self) -> None:
        self._create_legacy_with_one_shared_password()
        copy_legacy_console_db(_KEYS, self.db_path)
        with connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM notifiers").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM legacy_notifiers").fetchone()[0], 2,
            )

    def test_sessions_keyed_on_a_shared_password_are_gone(self) -> None:
        self._create_legacy_with_one_shared_password()
        copy_legacy_console_db(_KEYS, self.db_path)
        with connect(self.db_path) as conn:
            self.assertEqual(count_sessions(conn), 0)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        self.assertEqual(columns, {"token_hash", "user_id", "created_at", "expires_at"})

    def test_users_and_their_sessions_are_kept(self) -> None:
        """The admin keeps its id, so a session issued before still works."""
        self._create_legacy_with_users()
        copy_legacy_console_db(_KEYS, self.db_path)
        with connect(self.db_path) as conn:
            admin = get_admin(conn)
            self.assertEqual(count_sessions(conn), 1)
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual((admin.id, admin.last_sign_in_at), (ADMIN_ID, 150))

    def test_table_this_build_does_not_know_is_not_carried_over(self) -> None:
        """Nothing would read or prune it in the console db."""
        self._create_legacy_with_users()
        self._create_legacy(
            "CREATE TABLE user_sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL)",
        )
        copy_legacy_console_db(_KEYS, self.db_path)
        with connect(self.db_path) as conn:
            self.assertEqual(
                _table_names(conn),
                {"console_meta", "notifiers", "users", "sessions", "legacy_notifiers"},
            )

    def test_env_import_marker_is_kept(self) -> None:
        """Without it the env notifiers would be imported a second time."""
        self._create_legacy_with_one_shared_password()
        copy_legacy_console_db(_KEYS, self.db_path)
        with connect(self.db_path) as conn:
            marker = conn.execute(
                "SELECT value FROM console_meta WHERE key = 'notifiers_seeded_at'",
            ).fetchone()
        self.assertEqual(marker, ("2026-01-01T00:00:00Z",))

    def test_legacy_file_is_left_byte_for_byte(self) -> None:
        self._create_legacy_with_one_shared_password()
        before = _sha256(self.legacy_path)
        copy_legacy_console_db(_KEYS, self.db_path)
        self.assertEqual(_sha256(self.legacy_path), before)

    def test_console_db_is_owner_only(self) -> None:
        self._create_legacy_with_one_shared_password()
        copy_legacy_console_db(_KEYS, self.db_path)
        self.assertEqual(stat.S_IMODE(Path(self.db_path).stat().st_mode), 0o600)

    def test_an_existing_console_db_is_not_replaced(self) -> None:
        self._create_legacy_with_one_shared_password()
        with connect(self.db_path) as conn:
            save_test_admin(conn)
        self.assertFalse(copy_legacy_console_db(_KEYS, self.db_path))
        with connect(self.db_path) as conn:
            self.assertNotIn("legacy_notifiers", _table_names(conn))

    def test_nothing_is_made_without_a_legacy_file(self) -> None:
        self.assertFalse(copy_legacy_console_db(_KEYS, self.db_path))
        self.assertFalse(Path(self.db_path).exists())


    def test_nothing_of_the_console_db_is_readable(self) -> None:
        """Not in its rows, nor in the free pages the copy came with."""
        self._create_legacy_with_one_shared_password()
        copy_legacy_console_db(_KEYS, self.db_path)
        content = Path(self.db_path).read_bytes()
        self.assertNotIn(b"s3cret", content)
        self.assertNotIn(b"example.com", content)


class TestUpgradeFromVersion1(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        with connect(self.db_path) as conn:
            for number in range(200):
                conn.execute(
                    "INSERT INTO notifiers VALUES (?, ?, 'webhook', 'Hook', 1, NULL, ?, ?,"
                    " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (
                        f"n{number}", ADMIN_OWNER_ID,
                        '{"url":"https://example.com/a"}', '{"secret":"s3cret-one"}',
                    ),
                )
            conn.execute("PRAGMA user_version = 1")
            conn.commit()

    def _assert_nothing_readable(self) -> None:
        for path in Path(self.db_path).parent.iterdir():
            self.assertNotIn(b"s3cret", path.read_bytes(), path.name)
            self.assertNotIn(b"example.com", path.read_bytes(), path.name)

    def test_values_are_encrypted_and_no_copy_is_left_in_any_file(self) -> None:
        with connect(self.db_path, upgrade_steps=console_db_upgrade_steps(_KEYS)) as conn:
            self._assert_nothing_readable()
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            rows = OwnedNotifiers(conn, ADMIN_OWNER_ID).list_notifiers()
        self.assertEqual(len(rows), 200)
        self.assertEqual({row.secrets_json for row in rows}, {'{"secret":"s3cret-one"}'})

    def test_every_other_open_refuses_the_file(self) -> None:
        with self.assertRaises(SchemaVersionError), connect(self.db_path):
            pass

    def test_a_file_encrypted_but_not_stamped_is_finished(self) -> None:
        """The start stopped before the cleanup: the file still says version 1."""
        with connect(self.db_path, upgrade_steps=console_db_upgrade_steps(_KEYS)) as conn:
            conn.execute("PRAGMA user_version = 1")
            conn.execute(
                "INSERT INTO notifiers VALUES ('late', ?, 'webhook', 'Hook', 1, NULL, '{}', '{}',"
                " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')", (ADMIN_OWNER_ID,),
            )
            conn.commit()
        with connect(self.db_path, upgrade_steps=console_db_upgrade_steps(_KEYS)) as conn:
            self.assertEqual(len(OwnedNotifiers(conn, ADMIN_OWNER_ID).list_notifiers()), 201)


class TestEncryptNotifiersOfAllOwners(StoreTestCase):
    def _row(self, notifier_id: str, owner_id: OwnerId) -> NotifierRow:
        return NotifierRow(
            id=notifier_id, owner_id=owner_id, type="webhook", name="Hook", enabled=True,
            relays=None, settings_json='{"url":"u"}', secrets_json='{"secret":"s"}',
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        )

    def test_values_of_every_owner_go_to_the_current_key(self) -> None:
        with connect(self.db_path) as conn:
            for notifier_id, owner_id in (("n1", ADMIN_OWNER_ID), ("n2", USER_OWNER_ID)):
                OwnedNotifiers(conn, owner_id).insert_notifier(self._row(notifier_id, owner_id))
            changing = EncryptionKeys(OTHER_KEY, TEST_KEY)
            self.assertEqual(
                encrypt_notifiers_of_all_owners(conn, changing, accepts_plaintext=False), 4,
            )
            # The new key alone reads all of it, and there is nothing left to do.
            self.assertEqual(
                encrypt_notifiers_of_all_owners(
                    conn, EncryptionKeys(OTHER_KEY), accepts_plaintext=False,
                ), 0,
            )

    def test_plaintext_is_refused_in_a_file_of_this_version(self) -> None:
        with connect(self.db_path) as conn:
            OwnedNotifiers(conn, ADMIN_OWNER_ID).insert_notifier(self._row("n1", ADMIN_OWNER_ID))
            conn.execute("UPDATE notifiers SET settings = '{}'")
            with self.assertRaisesRegex(StoreCorruptError, "Notifier n1: stored settings"):
                encrypt_notifiers_of_all_owners(conn, _KEYS, accepts_plaintext=False)


class TestAdoptLegacyNotifiers(_LegacyFileTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._create_legacy_with_one_shared_password()
        copy_legacy_console_db(_KEYS, self.db_path)

    def test_every_notifier_goes_to_the_owner_with_its_values(self) -> None:
        with connect(self.db_path) as conn:
            self.assertEqual(adopt_legacy_notifiers(conn, ADMIN_OWNER_ID, _KEYS), 2)
            rows = OwnedNotifiers(conn, ADMIN_OWNER_ID).list_notifiers()
        self.assertEqual([row.id for row in rows], ["n1", "n2"])
        self.assertEqual({row.owner_id for row in rows}, {ADMIN_OWNER_ID})
        second = rows[1]
        self.assertEqual(
            (second.name, second.enabled, second.relays, second.secrets_json),
            ("Kraken only", False, ["kraken"], '{"secret":"s3cret-two"}'),
        )
        self.assertEqual(
            (second.created_at, second.updated_at),
            ("2026-01-03T00:00:00Z", "2026-01-03T00:00:00Z"),
        )

    def test_nobody_else_gets_them(self) -> None:
        with connect(self.db_path) as conn:
            adopt_legacy_notifiers(conn, ADMIN_OWNER_ID, _KEYS)
            self.assertEqual(OwnedNotifiers(conn, USER_OWNER_ID).list_notifiers(), [])

    def test_waiting_value_changed_in_the_file_is_refused(self) -> None:
        with connect(self.db_path) as conn:
            conn.execute("UPDATE legacy_notifiers SET secrets = settings")
            conn.commit()
            with self.assertRaises(StoreCorruptError):
                adopt_legacy_notifiers(conn, ADMIN_OWNER_ID, _KEYS)
            self.assertIn("legacy_notifiers", _table_names(conn))

    def test_table_they_waited_in_is_dropped(self) -> None:
        with connect(self.db_path) as conn:
            adopt_legacy_notifiers(conn, ADMIN_OWNER_ID, _KEYS)
            self.assertNotIn("legacy_notifiers", _table_names(conn))

    def test_second_call_adopts_nothing(self) -> None:
        """A start that follows a complete one must not insert them again."""
        with connect(self.db_path) as conn:
            adopt_legacy_notifiers(conn, ADMIN_OWNER_ID, _KEYS)
            self.assertEqual(adopt_legacy_notifiers(conn, ADMIN_OWNER_ID, _KEYS), 0)
            self.assertEqual(len(OwnedNotifiers(conn, ADMIN_OWNER_ID).list_notifiers()), 2)

    def test_nothing_to_adopt_in_a_console_db_that_was_never_a_legacy_file(self) -> None:
        fresh_path = str(Path(self.db_path).with_name("fresh.sqlite"))
        with connect(fresh_path) as conn:
            self.assertEqual(adopt_legacy_notifiers(conn, ADMIN_OWNER_ID, _KEYS), 0)
