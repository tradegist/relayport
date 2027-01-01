"""Notifiers — SQLite persistence.

SQL of the ``notifiers`` table, plus the marker in ``console_meta``
recording that the one-time env import ran.

A notifier belongs to one owner. Its rows are read and written through
``OwnedNotifiers``, which is bound to one owner and puts that owner in
every statement: another owner's notifier is not found, exactly like one
that does not exist.

Every connection is one the caller opened with ``connection.connect()`` in
the thread that uses it, and every write commits.

Type-agnostic: notifier settings and secrets are opaque JSON strings here.
``relay_core.notifier.records`` gives them their types. Both are stored
encrypted, the settings too: a webhook URL is often a secret by itself.
``OwnedNotifiers`` encrypts what it writes and decrypts what it reads.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Literal, get_args

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.loaded_key import get_loaded_key
from relay_core.encryption.stored_value import (
    StoredValueError,
    StoredValuePlace,
    decrypt_value,
    encrypt_value,
)
from relay_core.owner_id import OwnerId

_SEEDED_KEY = "notifiers_seeded_at"

# The columns of a notifier that are stored encrypted.
EncryptedColumn = Literal["settings", "secrets"]
ENCRYPTED_COLUMNS: tuple[EncryptedColumn, ...] = get_args(EncryptedColumn)


class StoreCorruptError(Exception):
    """A stored row cannot be read back.

    The message names the row and the problem, never the stored values —
    they may be secrets.
    """


@dataclass(frozen=True, slots=True)
class RelayPortPause:
    """RelayPort turned a notifier off because it wrote no trade for days."""

    paused_at: str
    after_days: int


@dataclass(frozen=True, slots=True)
class NotifierRow:
    """One stored notifier, with its settings and secrets decrypted."""

    id: str
    owner_id: OwnerId
    type: str
    name: str
    enabled: bool
    # None = every relay of the same owner.
    relays: list[str] | None
    # Both hold secrets, so neither is in the ``repr``.
    settings_json: str = field(repr=False)
    secrets_json: str = field(repr=False)
    created_at: str
    updated_at: str
    # When it was last turned on, by its creation or a change. None when it never was.
    turned_on_at: str | None
    # None while it is on, and when its owner turned it off.
    relayport_pause: RelayPortPause | None


def notifier_value_place(
    column: EncryptedColumn, owner_id: OwnerId, notifier_id: str,
) -> StoredValuePlace:
    """Where one encrypted value of a notifier is stored."""
    return StoredValuePlace(
        table="notifiers", column=column, owner_id=owner_id, row_key=(notifier_id,),
    )


def create_notifiers_table(conn: sqlite3.Connection) -> None:
    """Create the notifiers table if it is missing. Does not commit."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS notifiers ("
        "  id TEXT PRIMARY KEY,"
        "  owner_id TEXT NOT NULL,"
        "  type TEXT NOT NULL,"
        "  name TEXT NOT NULL,"
        "  enabled INTEGER NOT NULL,"
        "  relays TEXT,"
        "  settings TEXT NOT NULL,"
        "  secrets TEXT NOT NULL,"
        "  created_at TEXT NOT NULL,"
        "  updated_at TEXT NOT NULL,"
        "  turned_on_at TEXT,"
        "  paused_by_relayport_at TEXT,"
        "  paused_after_days INTEGER"
        ")"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS notifiers_by_owner"
        " ON notifiers (owner_id, created_at)"
    )


# Without ``owner_id``: ``OwnedNotifiers`` supplies it from the owner it is
# bound to, never from a row it is given.
_NOTIFIER_COLUMNS = (
    "id, type, name, enabled, relays, settings, secrets, created_at, updated_at,"
    " turned_on_at, paused_by_relayport_at, paused_after_days"
)


def _decode_relays(raw: str | None, notifier_id: str) -> list[str] | None:
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StoreCorruptError(
            f"Notifier {notifier_id}: stored relay scope is not valid JSON"
        ) from exc
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise StoreCorruptError(
            f"Notifier {notifier_id}: stored relay scope is not a list of relay ids"
        )
    return value


def _to_relayport_pause(
    paused_at: str | None, after_days: int | None,
) -> RelayPortPause | None:
    if paused_at is None or after_days is None:
        return None
    return RelayPortPause(paused_at=paused_at, after_days=after_days)


def _encode_relays(relays: list[str] | None) -> str | None:
    return None if relays is None else json.dumps(relays)


def _pause_values(pause: RelayPortPause | None) -> tuple[str | None, int | None]:
    return (None, None) if pause is None else (pause.paused_at, pause.after_days)


class OwnedNotifiers:
    """The notifiers of one owner.

    Every statement names ``owner_id``, bound to the owner given here.
    A caller cannot reach another owner's rows through it, whatever
    notifier id it passes.

    Settings and secrets are encrypted and decrypted with the key loaded at
    startup.
    """

    def __init__(self, conn: sqlite3.Connection, owner_id: OwnerId) -> None:
        self._conn = conn
        self._owner_id = owner_id
        self._key = get_loaded_key()

    def _encrypt(self, column: EncryptedColumn, notifier_id: str, value: str) -> str:
        return encrypt_value(
            value, notifier_value_place(column, self._owner_id, notifier_id), self._key,
        )

    def _decrypt(self, column: EncryptedColumn, notifier_id: str, stored: str) -> str:
        try:
            return decrypt_value(
                stored, notifier_value_place(column, self._owner_id, notifier_id),
                EncryptionKeys(self._key),
            )
        except StoredValueError as exc:
            raise StoreCorruptError(
                f"Notifier {notifier_id}: stored {column} cannot be read: {exc}"
            ) from None

    def _to_row(
        self,
        raw: tuple[
            str, str, str, int, str | None, str, str, str, str, str | None, str | None, int | None,
        ],
    ) -> NotifierRow:
        (
            notifier_id, type_, name, enabled, relays, settings, secrets, created, updated,
            turned_on_at, paused_by_relayport_at, paused_after_days,
        ) = raw
        return NotifierRow(
            id=notifier_id,
            owner_id=self._owner_id,
            type=type_,
            name=name,
            enabled=bool(enabled),
            relays=_decode_relays(relays, notifier_id),
            settings_json=self._decrypt("settings", notifier_id, settings),
            secrets_json=self._decrypt("secrets", notifier_id, secrets),
            created_at=created,
            updated_at=updated,
            turned_on_at=turned_on_at,
            relayport_pause=_to_relayport_pause(paused_by_relayport_at, paused_after_days),
        )

    def _require_own(self, row: NotifierRow) -> None:
        if row.owner_id != self._owner_id:
            raise RuntimeError(
                f"Notifier {row.id} belongs to another owner than the one this "
                "store is bound to"
            )

    def list_notifiers(self) -> list[NotifierRow]:
        """Return the owner's notifiers, oldest first (stable display order)."""
        cursor = self._conn.execute(
            f"SELECT {_NOTIFIER_COLUMNS} FROM notifiers WHERE owner_id = ?"
            " ORDER BY created_at, rowid",
            (self._owner_id,),
        )
        return [self._to_row(raw) for raw in cursor]

    def list_notifiers_of_type(self, notifier_type: str) -> list[NotifierRow]:
        """Return the owner's notifiers of one type, oldest first.

        Those of another type are not read: nothing of them is decrypted, and
        one that cannot be read back does not fail the call.
        """
        cursor = self._conn.execute(
            f"SELECT {_NOTIFIER_COLUMNS} FROM notifiers WHERE owner_id = ? AND type = ?"
            " ORDER BY created_at, rowid",
            (self._owner_id, notifier_type),
        )
        return [self._to_row(raw) for raw in cursor]

    def get_notifier(self, notifier_id: str) -> NotifierRow | None:
        """Return one of the owner's notifiers, or None.

        None for an id that does not exist and for another owner's alike.
        """
        raw = self._conn.execute(
            f"SELECT {_NOTIFIER_COLUMNS} FROM notifiers WHERE id = ? AND owner_id = ?",
            (notifier_id, self._owner_id),
        ).fetchone()
        return None if raw is None else self._to_row(raw)

    def insert_without_commit(self, row: NotifierRow) -> None:
        """Insert a notifier inside a transaction the caller commits."""
        self._require_own(row)
        self._conn.execute(
            f"INSERT INTO notifiers (owner_id, {_NOTIFIER_COLUMNS})"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self._owner_id, row.id, row.type, row.name, int(row.enabled),
                _encode_relays(row.relays),
                self._encrypt("settings", row.id, row.settings_json),
                self._encrypt("secrets", row.id, row.secrets_json),
                row.created_at, row.updated_at, row.turned_on_at,
                *_pause_values(row.relayport_pause),
            ),
        )

    def insert_notifier(self, row: NotifierRow) -> None:
        self.insert_without_commit(row)
        self._conn.commit()

    def update_notifier(self, row: NotifierRow) -> bool:
        """Overwrite a notifier's mutable columns. Returns False if it is gone."""
        self._require_own(row)
        cursor = self._conn.execute(
            "UPDATE notifiers SET name = ?, enabled = ?, relays = ?, settings = ?,"
            " secrets = ?, updated_at = ?, turned_on_at = ?, paused_by_relayport_at = ?,"
            " paused_after_days = ? WHERE id = ? AND owner_id = ?",
            (
                row.name, int(row.enabled), _encode_relays(row.relays),
                self._encrypt("settings", row.id, row.settings_json),
                self._encrypt("secrets", row.id, row.secrets_json),
                row.updated_at, row.turned_on_at, *_pause_values(row.relayport_pause),
                row.id, self._owner_id,
            ),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def pause_without_commit(self, notifier_id: str, pause: RelayPortPause) -> bool:
        """Turn a notifier off for RelayPort, inside a transaction the caller commits.

        Returns False when it is gone or already off.
        """
        return self._conn.execute(
            "UPDATE notifiers SET enabled = 0, paused_by_relayport_at = ?, paused_after_days = ?"
            " WHERE id = ? AND owner_id = ? AND enabled = 1",
            (*_pause_values(pause), notifier_id, self._owner_id),
        ).rowcount > 0

    def delete_notifier(self, notifier_id: str) -> bool:
        """Delete a notifier. Returns False if the owner has none with that id."""
        cursor = self._conn.execute(
            "DELETE FROM notifiers WHERE id = ? AND owner_id = ?",
            (notifier_id, self._owner_id),
        )
        self._conn.commit()
        return cursor.rowcount > 0


def is_seeded(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM console_meta WHERE key = ?", (_SEEDED_KEY,),
    ).fetchone()
    return row is not None


def seed_notifiers(
    conn: sqlite3.Connection,
    owner_id: OwnerId,
    rows: list[NotifierRow],
    seeded_at: str,
) -> bool:
    """Insert the imported notifiers for *owner_id* and the seed marker.

    One transaction. The marker is one for the whole deployment: the env
    import runs once, for the owner of the relays env defines.

    Claiming the marker IS the check: ``INSERT OR IGNORE`` inserts it only
    if no other process got there first, so two processes booting together
    cannot both import. Returns False (and writes nothing) when the store
    was already seeded.
    """
    notifiers = OwnedNotifiers(conn, owner_id)
    try:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO console_meta (key, value) VALUES (?, ?)",
            (_SEEDED_KEY, seeded_at),
        )
        if cursor.rowcount == 0:
            conn.rollback()
            return False
        for row in rows:
            notifiers.insert_without_commit(row)
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    return True
