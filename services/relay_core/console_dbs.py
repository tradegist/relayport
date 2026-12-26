"""The first thing a start does with the web console on: its databases.

``prepare_console_dbs`` loads the encryption key, brings the console db and
the deliveries db to this build's schema and to the current key, and makes
sure that nothing readable is left behind. It runs before the relay serves,
polls or sends anything. With the web console off it does not run.
"""

import contextlib
import logging
import sqlite3
from pathlib import Path

from . import dedup
from .console.auth.users import sync_admin_from_env
from .console_db.all_owners import encrypt_notifiers_of_all_owners
from .console_db.connection import FILE_DESCRIPTION as CONSOLE_DB_DESCRIPTION
from .console_db.connection import MARKERS_TABLE as CONSOLE_MARKERS_TABLE
from .console_db.connection import connect as connect_console_db
from .console_db.migration import (
    KEY_ID_MARKER,
    adopt_legacy_notifiers,
    console_db_upgrade_steps,
    copy_legacy_console_db,
)
from .console_db.migration import LEGACY_FILE_COPIED_MARKER as CONSOLE_COPIED_MARKER
from .console_db.notifiers import StoreCorruptError
from .console_db.settings import (
    LEGACY_CONSOLE_DB_FILE_NAME,
    get_console_db_path,
    get_legacy_console_db_path,
)
from .console_db.users import owner_id_of_user
from .dedup.hashed_book_trade_keys import (
    has_plaintext_book_trade_keys,
    hash_stored_book_trade_keys,
)
from .deliveries.all_owners import encrypt_payloads_of_all_owners
from .deliveries.migration import LEGACY_FILE_COPIED_MARKER as DELIVERIES_COPIED_MARKER
from .deliveries.migration import deliveries_db_upgrade_steps, migrate_legacy_deliveries_db
from .deliveries.retries import end_unreadable_retries
from .deliveries.settings import (
    LEGACY_DELIVERIES_DB_FILE_NAME,
    get_deliveries_db_path,
    get_legacy_deliveries_db_path,
)
from .deliveries.store import FILE_DESCRIPTION as DELIVERIES_DB_DESCRIPTION
from .deliveries.store import MARKERS_TABLE as DELIVERIES_MARKERS_TABLE
from .deliveries.store import connect as connect_deliveries_db
from .encryption.keys import EncryptionKeys, load_encryption_keys
from .encryption.loaded_key import set_loaded_key
from .encryption.stored_value import StoredValueError
from .markers import delete_marker, read_marker, write_marker
from .owner_id import OwnerId
from .stored_keys import find_stored_key_ids, refuse_unknown_keys
from .versioned_db import (
    DeletedContentError,
    SchemaVersionError,
    delete_legacy_db,
    is_legacy_db_beside,
    overwrite_deleted_content,
    remove_deleted_content,
)

log = logging.getLogger("relays")

# Set in the console db while the dedup db may still hold readable
# book-trade keys that were replaced.
_DEDUP_CLEANUP_MARKER = "book_trade_key_cleanup_pending"


def _name_key(conn: sqlite3.Connection, key_id: str) -> None:
    """Write which key the console db is encrypted with. Commits."""
    if read_marker(conn, CONSOLE_MARKERS_TABLE, KEY_ID_MARKER) != key_id:
        write_marker(conn, CONSOLE_MARKERS_TABLE, KEY_ID_MARKER, key_id)
        conn.commit()


def _encrypt_notifiers(
    conn: sqlite3.Connection, keys: EncryptionKeys, *, is_key_changing: bool,
) -> None:
    """Bring every notifier to the current key, and check that each can be read.

    During a key change the file is cleaned even when nothing was left to
    write: an earlier start may have stopped before its cleanup.
    """
    overwrite_deleted_content(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        written_count = encrypt_notifiers_of_all_owners(conn, keys, accepts_plaintext=False)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    if written_count or is_key_changing:
        remove_deleted_content(conn, file_description=CONSOLE_DB_DESCRIPTION)


def _encrypt_payloads(
    conn: sqlite3.Connection, keys: EncryptionKeys, *, is_key_changing: bool, now: int,
) -> None:
    """The same for the payloads. A retry that cannot be read is ended."""
    overwrite_deleted_content(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = encrypt_payloads_of_all_owners(conn, keys, accepts_plaintext=False)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    end_unreadable_retries(conn, result.unreadable, now=now)
    if result.written_count or result.unreadable or is_key_changing:
        remove_deleted_content(conn, file_description=DELIVERIES_DB_DESCRIPTION)


def _hash_stored_book_trade_keys(console_conn: sqlite3.Connection, keys: EncryptionKeys) -> None:
    """Replace the readable book-trade keys of the dedup db with hashes.

    The rows of a relay that ran with the web console off hold them. The
    marker makes the next start clean the file when this one is
    interrupted after the rows were replaced.
    """
    # Read on each call, not at import: tests point it to another file.
    dedup_db_path = Path(dedup.DEDUP_DB_PATH)
    if not dedup_db_path.exists():
        return
    with contextlib.closing(dedup.init_db(dedup_db_path)) as conn:
        is_cleanup_pending = (
            read_marker(console_conn, CONSOLE_MARKERS_TABLE, _DEDUP_CLEANUP_MARKER) is not None
        )
        if not is_cleanup_pending and not has_plaintext_book_trade_keys(conn):
            return
        write_marker(console_conn, CONSOLE_MARKERS_TABLE, _DEDUP_CLEANUP_MARKER, "1")
        console_conn.commit()
        overwrite_deleted_content(conn)
        replaced_count = hash_stored_book_trade_keys(conn, keys.current)
        remove_deleted_content(conn, file_description="The dedup db")
    delete_marker(console_conn, CONSOLE_MARKERS_TABLE, _DEDUP_CLEANUP_MARKER)
    console_conn.commit()
    log.info("Dedup db: %d book-trade key(s) replaced with hashes", replaced_count)


def _delete_or_report_legacy_db(
    conn: sqlite3.Connection,
    *,
    markers_table: str,
    copied_marker: str,
    legacy_path: Path,
    new_path: Path,
    file_name: str,
) -> None:
    """Delete the legacy file this database was made from.

    Only one that this deployment recorded as copied. Any other legacy file
    is reported: it holds readable secrets, and may hold the only copy of
    something. Call it after everything in the new file was read back.
    """
    if read_marker(conn, markers_table, copied_marker) is not None:
        is_deleted = delete_legacy_db(legacy_path=legacy_path, new_path=new_path)
        # Cleared afterwards, so that a file added later is never deleted.
        delete_marker(conn, markers_table, copied_marker)
        conn.commit()
        if is_deleted:
            log.info("Web console: %s was copied, encrypted and deleted", file_name)
        return
    try:
        is_beside = is_legacy_db_beside(legacy_path=legacy_path, new_path=new_path)
    except sqlite3.Error as exc:
        # Not used by this build, so it must not stop the start.
        log.warning(
            "Web console: %s cannot be read (%s) and is not used",
            file_name, type(exc).__name__,
        )
        return
    if is_beside:
        log.warning(
            "Web console: %s, a file of an earlier version, is not used and holds "
            "readable data. Delete it, and any file named %s-wal or %s-shm, when you "
            "do not need it", file_name, file_name, file_name,
        )


def _prepare(keys: EncryptionKeys, *, is_key_changing: bool, now: int) -> OwnerId:
    if copy_legacy_console_db(keys):
        log.info("Web console: the console db was made from the file of an earlier version")
    with connect_console_db(upgrade_steps=console_db_upgrade_steps(keys)) as conn:
        # Until the change is complete the marker names the previous key: a
        # start that stops half-way is then recognised, and does it again.
        _name_key(
            conn,
            keys.previous.key_id if is_key_changing and keys.previous else keys.current.key_id,
        )
        _encrypt_notifiers(conn, keys, is_key_changing=is_key_changing)

    owner_id = owner_id_of_user(sync_admin_from_env(now=now))
    with connect_console_db() as conn:
        adopted_count = adopt_legacy_notifiers(conn, owner_id, keys)
    if adopted_count:
        log.info(
            "Web console: %d notifier(s) of the earlier console db now belong to the admin",
            adopted_count,
        )
    if migrate_legacy_deliveries_db(owner_id, keys):
        log.info(
            "Web console: the deliveries db was made from the file of an earlier "
            "version, with its rows given to the admin"
        )
    with (
        connect_deliveries_db(upgrade_steps=deliveries_db_upgrade_steps(keys)) as deliveries_conn,
        connect_console_db() as console_conn,
    ):
        _encrypt_payloads(deliveries_conn, keys, is_key_changing=is_key_changing, now=now)
        _name_key(console_conn, keys.current.key_id)
        _hash_stored_book_trade_keys(console_conn, keys)

        # Adoption wrote the notifiers again since they were last checked.
        encrypt_notifiers_of_all_owners(console_conn, keys, accepts_plaintext=False)
        _delete_or_report_legacy_db(
            console_conn, markers_table=CONSOLE_MARKERS_TABLE,
            copied_marker=CONSOLE_COPIED_MARKER,
            legacy_path=get_legacy_console_db_path(), new_path=Path(get_console_db_path()),
            file_name=LEGACY_CONSOLE_DB_FILE_NAME,
        )
        _delete_or_report_legacy_db(
            deliveries_conn, markers_table=DELIVERIES_MARKERS_TABLE,
            copied_marker=DELIVERIES_COPIED_MARKER,
            legacy_path=get_legacy_deliveries_db_path(), new_path=Path(get_deliveries_db_path()),
            file_name=LEGACY_DELIVERIES_DB_FILE_NAME,
        )
    return owner_id


def prepare_console_dbs(*, now: int) -> OwnerId:
    """Bring the web console's databases to this build's schema and key.

    Before anything else opens either file:

    1. The encryption key is loaded, and refused when something stored was
       encrypted with another one. Nothing is written before this check.
    2. A console db of an earlier build is copied or upgraded, with its
       values encrypted (``console_db.migration``).
    3. The admin is created or updated from env. Sign-in needs its row, and
       a password changed in env must end the admin's sessions before the
       API serves a request.
    4. What an earlier build left without an owner is given to the admin.
    5. The deliveries db is copied or upgraded the same way.
    6. With a previous key supplied, what it encrypted is encrypted with
       the current one. The console db names the current key last.
    7. Readable book-trade keys in the dedup db are replaced with hashes.
    8. Once every value was read back, the files of the earlier build that
       were copied are deleted.

    Each step is safe to run again: a start that was interrupted is
    finished by the next one. No fill becomes unprocessed, so no trade is
    sent again.

    Blocking (SQLite, Argon2).

    Returns the admin's owner id: the admin owns every relay defined in env.

    Raises:
        SystemExit: When the key is missing, invalid or not the one that was
            used, or when a file has a schema version this build does not
            read, or cannot be read or written.
    """
    keys = load_encryption_keys()
    try:
        stored_key_ids = find_stored_key_ids()
        refuse_unknown_keys(stored_key_ids, keys)
        # Every store that encrypts takes the key from here.
        set_loaded_key(keys.current)
        is_key_changing = (
            keys.previous is not None and keys.previous.key_id in stored_key_ids
        )
        owner_id = _prepare(keys, is_key_changing=is_key_changing, now=now)
    except SchemaVersionError as exc:
        raise SystemExit(
            f"{exc}. A file written by a newer RelayPort needs that version. If "
            "CONSOLE_DB_PATH or DELIVERIES_DB_PATH names a file kept from an "
            "older RelayPort, set it to a new file name in the same directory, "
            f"and name the older file {LEGACY_CONSOLE_DB_FILE_NAME} (console db) "
            f"or {LEGACY_DELIVERIES_DB_FILE_NAME} (deliveries db): only a file "
            "with that name is copied into the new one. If a file with the older "
            "file's name plus -wal is next to it, rename that one the same way: "
            "it can hold rows not yet in the older file."
        ) from exc
    except StoreCorruptError as exc:
        raise SystemExit(
            f"The console db is damaged — {exc}. Restore a backup of it, or see "
            "the README for how to start without it"
        ) from None
    except StoredValueError as exc:
        raise SystemExit(f"A stored value cannot be read — {exc}") from None
    except DeletedContentError as exc:
        raise SystemExit(f"Cannot finish encrypting: {exc}") from None
    except (sqlite3.Error, OSError) as exc:
        # The type only: the message can hold a file path.
        raise SystemExit(
            "Cannot prepare the web console's databases "
            f"({type(exc).__name__}) — check CONSOLE_DB_PATH, DELIVERIES_DB_PATH "
            "and the relay-config volume"
        ) from exc
    if is_key_changing:
        log.info("Web console: everything stored is now encrypted with the new key")
    if keys.previous is not None:
        log.warning(
            "Web console: the previous encryption key is still supplied and no longer "
            "needed — run `make encryption-key FINISH=1` to delete it"
        )
    return owner_id
