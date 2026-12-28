"""The first thing a start does with the web console on: its databases.

``prepare_console_dbs`` loads the encryption key, opens the console db and
the deliveries db, brings what they hold to the current key, and makes sure
that nothing readable is left behind. It runs before the relay serves,
polls or sends anything. With the web console off it does not run.
"""

import contextlib
import logging
import sqlite3
from collections.abc import Collection
from pathlib import Path

from . import dedup
from .alerter import send_alert
from .console.auth.users import sync_admin_from_env
from .console_db.all_owners import (
    encrypt_google_connections_of_all_owners,
    encrypt_notifiers_of_all_owners,
)
from .console_db.connection import FILE_DESCRIPTION as CONSOLE_DB_DESCRIPTION
from .console_db.connection import KEY_ID_MARKER
from .console_db.connection import MARKERS_TABLE as CONSOLE_MARKERS_TABLE
from .console_db.connection import connect as connect_console_db
from .console_db.notifiers import StoreCorruptError
from .console_db.users import owner_id_of_user
from .dedup.hashed_book_trade_keys import (
    has_plaintext_book_trade_keys,
    hash_stored_book_trade_keys,
)
from .deliveries.all_owners import (
    delete_made_up_latest_trades_of_all_owners,
    encrypt_latest_trades_of_all_owners,
    encrypt_payloads_of_all_owners,
)
from .deliveries.latest_trades import OwnedLatestTrades
from .deliveries.retries import end_unreadable_retries
from .deliveries.store import FILE_DESCRIPTION as DELIVERIES_DB_DESCRIPTION
from .deliveries.store import connect as connect_deliveries_db
from .deliveries.trade_queue.all_owners import encrypt_trade_queue_of_all_owners
from .encryption.keys import EncryptionKeys, load_encryption_keys
from .encryption.loaded_key import set_loaded_key
from .encryption.stored_value import StoredValueError
from .markers import delete_marker, read_marker, write_marker
from .owner_id import OwnerId
from .relay_id import RelayId
from .stored_keys import find_stored_key_ids, refuse_unknown_keys
from .versioned_db import (
    DeletedContentError,
    SchemaVersionError,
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


def _alert_deleted_google_connections(connection_ids: list[str]) -> None:
    """Tell the host that damaged Google connections were deleted."""
    if not connection_ids:
        return
    log.error(
        "Google connection(s) %s cannot be read and were deleted — their users must "
        "connect Google again",
        ", ".join(connection_ids),
    )
    send_alert(
        subject=f"[relayport] {len(connection_ids)} stored Google connection(s) deleted",
        body=(
            f"Connection ids: {', '.join(connection_ids)}\n"
            "\n"
            "What was stored for them was changed or damaged in the console db, so it "
            "cannot be decrypted. They were deleted: their users must connect their "
            "Google account again. RelayPort's access was not ended at Google.\n"
        ),
        key="google-connections-deleted",
    )


def _encrypt_console_db(
    conn: sqlite3.Connection, keys: EncryptionKeys, *, is_key_changing: bool,
) -> None:
    """Bring the console db to the current key, and check that all of it can be read.

    A notifier that cannot be read stops the start. A Google connection that
    cannot be read is deleted, and the host is told.

    During a key change the file is cleaned even when nothing was left to
    write: an earlier start may have stopped before its cleanup.
    """
    overwrite_deleted_content(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        written_count = encrypt_notifiers_of_all_owners(conn, keys)
        google_connections = encrypt_google_connections_of_all_owners(conn, keys)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    # Before the cleanup, which can stop the start: the rows are gone already.
    _alert_deleted_google_connections(google_connections.deleted_ids)
    if (
        written_count or google_connections.written_count or google_connections.deleted_ids
        or is_key_changing
    ):
        remove_deleted_content(conn, file_description=CONSOLE_DB_DESCRIPTION)


def _encrypt_deliveries_db(
    conn: sqlite3.Connection, keys: EncryptionKeys, *, is_key_changing: bool, now: int,
) -> None:
    """The same for the deliveries db. A retry that cannot be read is ended.

    A latest trade that cannot be read is deleted, without an alert: the next
    trade takes its place. Made-up ones never outlive the run that made them.
    A waiting part of the trade queue that cannot be read is deleted and its
    trades are counted as lost: the queue's upkeep tells their owner.
    """
    overwrite_deleted_content(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        payloads = encrypt_payloads_of_all_owners(conn, keys)
        delete_made_up_latest_trades_of_all_owners(conn)
        emptied_slots = encrypt_latest_trades_of_all_owners(conn, keys)
        trade_queue = encrypt_trade_queue_of_all_owners(conn, keys, now=now)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    end_unreadable_retries(conn, payloads.unreadable, now=now)
    for slot in emptied_slots:
        log.error(
            "[%s] The latest trade from %s could not be read and was deleted",
            slot.relay_id, slot.source,
        )
    if trade_queue.unreadable_part_count:
        log.error(
            "%d waiting part(s) of the trade queue could not be read and were deleted — "
            "their trades are recorded as not delivered",
            trade_queue.unreadable_part_count,
        )
    if (
        payloads.written_count or payloads.unreadable or is_key_changing
        or trade_queue.written_count or trade_queue.unreadable_part_count
    ):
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


def _prepare(keys: EncryptionKeys, *, is_key_changing: bool, now: int) -> OwnerId:
    with connect_console_db() as conn:
        # Until the change is complete the marker names the previous key: a
        # start that stops half-way is then recognised, and does it again.
        _name_key(
            conn,
            keys.previous.key_id if is_key_changing and keys.previous else keys.current.key_id,
        )
        _encrypt_console_db(conn, keys, is_key_changing=is_key_changing)

    owner_id = owner_id_of_user(sync_admin_from_env(now=now))
    with connect_deliveries_db() as deliveries_conn, connect_console_db() as console_conn:
        _encrypt_deliveries_db(deliveries_conn, keys, is_key_changing=is_key_changing, now=now)
        _name_key(console_conn, keys.current.key_id)
        _hash_stored_book_trade_keys(console_conn, keys)
    return owner_id


def prepare_console_dbs(*, now: int) -> OwnerId:
    """Open the web console's databases and bring them to the current key.

    Before anything else opens either file:

    1. The encryption key is loaded, and refused when something stored was
       encrypted with another one. Nothing is written before this check.
    2. The console db is opened, or created. With a previous key supplied,
       what it encrypted is encrypted with the current one.
    3. The admin is created or updated from env. Sign-in needs its row, and
       a password changed in env must end the admin's sessions before the
       API serves a request.
    4. The same as step 2 for the deliveries db. The console db names the
       current key last.
    5. Readable book-trade keys in the dedup db are replaced with hashes.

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
            f"{exc}. RelayPort does not convert a file of another version. If a "
            "newer RelayPort wrote it, run that version again. Otherwise delete the "
            "file, with those next to it that have the same name plus -wal or -shm: "
            "the next start creates a new one. The console db is the file "
            "CONSOLE_DB_PATH names (console.sqlite on the relay-config volume when it "
            "is not set), and the deliveries db is the file DELIVERIES_DB_PATH names "
            "(deliveries.sqlite on the same volume when it is not set). Deleting the "
            "console db loses the notifiers set up in the web console (those defined "
            "in env are imported again) and the connected Google accounts; the retries "
            "that were waiting are then not sent, and the web console no longer shows the "
            "earlier delivery records. "
            "Deleting the deliveries db loses the delivery records, the retries "
            "that were waiting and the trades that were waiting to be written by a "
            "notifier that keeps them, and turns the latest trade of every relay back on"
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


def delete_latest_trades_of_relays_not_loaded(
    owner_id: OwnerId, loaded_relay_ids: Collection[RelayId],
) -> None:
    """Delete the latest trades of the relays *owner_id* no longer runs.

    Whether such a relay keeps its latest trades stays stored, for when it
    comes back. A failure is logged and does not stop the start: it must not
    keep trades from being delivered, and the next start tries again.

    Blocking (SQLite).
    """
    try:
        with connect_deliveries_db() as conn:
            deleted_count = OwnedLatestTrades(conn, owner_id).delete_trades_of_other_relays(
                loaded_relay_ids,
            )
    except (sqlite3.Error, OSError, SchemaVersionError) as exc:
        # The type only: the message can hold a file path.
        log.error(
            "The latest trades of the relays that are not loaded could not be deleted (%s)",
            type(exc).__name__,
        )
        return
    if deleted_count:
        log.info("Deleted %d latest trade(s) of relays that are not loaded", deleted_count)
