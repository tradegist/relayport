"""Web console config store — SQLite persistence.

Holds what the operator configures through the console (notifiers), the
login sessions, and a marker recording that the one-time env import ran.
The file lives on the ``relay-config`` named volume so it survives deploys.

Secrets are stored in plaintext — the same trust boundary as the ``.env``
file on the same host. The file is created owner-only.

Threading: a ``sqlite3.Connection`` is never shared across threads. Every
caller opens its own connection inside the thread that uses it (see
``connect()``) and closes it when done. Every write commits explicitly.

This module is type-agnostic: notifier settings and secrets are opaque
JSON strings here. ``relay_core.console.notifiers`` gives them their types.
"""

import contextlib
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .settings import get_console_db_path

_SEEDED_KEY = "notifiers_seeded_at"


class StoreCorruptError(Exception):
    """A stored row cannot be read back.

    The message names the row and the problem, never the stored values —
    they may be secrets.
    """


@dataclass(frozen=True, slots=True)
class NotifierRow:
    """One stored notifier, exactly as persisted."""

    id: str
    type: str
    name: str
    enabled: bool
    # None = every relay.
    relays: list[str] | None
    settings_json: str
    secrets_json: str
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class SessionRow:
    token_hash: str
    password_fp: str
    expires_at: int


def init_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open (or create) the config store and return a connection.

    Called on every connection open, so the steady state must stay cheap:
    ``CREATE TABLE IF NOT EXISTS`` is a no-op once the tables exist. Any
    future column migration must follow the PRAGMA-gated, race-safe
    pattern used by ``relay_core.dedup.init_db``.
    """
    path = Path(db_path or get_console_db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create the file owner-only before SQLite opens it: it holds secrets.
    # SQLite gives its -wal / -shm side files the main file's permissions.
    path.touch(mode=0o600, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS notifiers ("
        "  id TEXT PRIMARY KEY,"
        "  type TEXT NOT NULL,"
        "  name TEXT NOT NULL,"
        "  enabled INTEGER NOT NULL,"
        "  relays TEXT,"
        "  settings TEXT NOT NULL,"
        "  secrets TEXT NOT NULL,"
        "  created_at TEXT NOT NULL,"
        "  updated_at TEXT NOT NULL"
        ")"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sessions ("
        "  token_hash TEXT PRIMARY KEY,"
        "  password_fp TEXT NOT NULL,"
        "  created_at INTEGER NOT NULL,"
        "  expires_at INTEGER NOT NULL"
        ")"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS console_meta ("
        "  key TEXT PRIMARY KEY,"
        "  value TEXT NOT NULL"
        ")"
    )
    conn.commit()
    return conn


@contextlib.contextmanager
def connect(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Open a connection for the current thread and close it afterwards."""
    conn = init_db(db_path)
    try:
        yield conn
    finally:
        conn.close()


# ── Notifiers ────────────────────────────────────────────────────────

_NOTIFIER_COLUMNS = (
    "id, type, name, enabled, relays, settings, secrets, created_at, updated_at"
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
            f"Notifier {notifier_id}: stored relay scope is not a list of names"
        )
    return value


def _to_row(raw: tuple[str, str, str, int, str | None, str, str, str, str]) -> NotifierRow:
    notifier_id, type_, name, enabled, relays, settings, secrets, created, updated = raw
    return NotifierRow(
        id=notifier_id,
        type=type_,
        name=name,
        enabled=bool(enabled),
        relays=_decode_relays(relays, notifier_id),
        settings_json=settings,
        secrets_json=secrets,
        created_at=created,
        updated_at=updated,
    )


def _encode_relays(relays: list[str] | None) -> str | None:
    return None if relays is None else json.dumps(relays)


def list_notifiers(conn: sqlite3.Connection) -> list[NotifierRow]:
    """Return every notifier, oldest first (stable display order)."""
    cursor = conn.execute(
        f"SELECT {_NOTIFIER_COLUMNS} FROM notifiers ORDER BY created_at, rowid"
    )
    return [_to_row(raw) for raw in cursor]


def get_notifier(conn: sqlite3.Connection, notifier_id: str) -> NotifierRow | None:
    raw = conn.execute(
        f"SELECT {_NOTIFIER_COLUMNS} FROM notifiers WHERE id = ?", (notifier_id,),
    ).fetchone()
    return None if raw is None else _to_row(raw)


def _insert(conn: sqlite3.Connection, row: NotifierRow) -> None:
    conn.execute(
        f"INSERT INTO notifiers ({_NOTIFIER_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row.id, row.type, row.name, int(row.enabled), _encode_relays(row.relays),
            row.settings_json, row.secrets_json, row.created_at, row.updated_at,
        ),
    )


def insert_notifier(conn: sqlite3.Connection, row: NotifierRow) -> None:
    _insert(conn, row)
    conn.commit()


def update_notifier(conn: sqlite3.Connection, row: NotifierRow) -> bool:
    """Overwrite a notifier's mutable columns. Returns False if it is gone."""
    cursor = conn.execute(
        "UPDATE notifiers SET name = ?, enabled = ?, relays = ?, settings = ?,"
        " secrets = ?, updated_at = ? WHERE id = ?",
        (
            row.name, int(row.enabled), _encode_relays(row.relays),
            row.settings_json, row.secrets_json, row.updated_at, row.id,
        ),
    )
    conn.commit()
    return cursor.rowcount > 0


def delete_notifier(conn: sqlite3.Connection, notifier_id: str) -> bool:
    """Delete a notifier. Returns False if it did not exist."""
    cursor = conn.execute("DELETE FROM notifiers WHERE id = ?", (notifier_id,))
    conn.commit()
    return cursor.rowcount > 0


# ── One-time env import marker ───────────────────────────────────────


def is_seeded(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM console_meta WHERE key = ?", (_SEEDED_KEY,),
    ).fetchone()
    return row is not None


def seed_notifiers(
    conn: sqlite3.Connection, rows: list[NotifierRow], seeded_at: str,
) -> bool:
    """Insert the imported notifiers and the seed marker in one transaction.

    Claiming the marker IS the check: ``INSERT OR IGNORE`` inserts it only
    if no other process got there first, so two processes booting together
    cannot both import. Returns False (and writes nothing) when the store
    was already seeded.
    """
    try:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO console_meta (key, value) VALUES (?, ?)",
            (_SEEDED_KEY, seeded_at),
        )
        if cursor.rowcount == 0:
            conn.rollback()
            return False
        for row in rows:
            _insert(conn, row)
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    return True


# ── Sessions ─────────────────────────────────────────────────────────


def insert_session(
    conn: sqlite3.Connection,
    *,
    token_hash: str,
    password_fp: str,
    created_at: int,
    expires_at: int,
) -> None:
    conn.execute(
        "INSERT INTO sessions (token_hash, password_fp, created_at, expires_at)"
        " VALUES (?, ?, ?, ?)",
        (token_hash, password_fp, created_at, expires_at),
    )
    conn.commit()


def get_session(conn: sqlite3.Connection, token_hash: str) -> SessionRow | None:
    raw = conn.execute(
        "SELECT token_hash, password_fp, expires_at FROM sessions WHERE token_hash = ?",
        (token_hash,),
    ).fetchone()
    if raw is None:
        return None
    return SessionRow(token_hash=raw[0], password_fp=raw[1], expires_at=raw[2])


def delete_session(conn: sqlite3.Connection, token_hash: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
    conn.commit()


def delete_expired_sessions(conn: sqlite3.Connection, now: int) -> None:
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
    conn.commit()
