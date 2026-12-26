"""Key/value markers a database file keeps about itself.

Each versioned file has one such table (``console_meta``,
``deliveries_meta``) for facts about the file and the deployment, never for
what a user owns. No function here commits: a marker is written in the
transaction of the change it records.
"""

import sqlite3


def create_markers_table(conn: sqlite3.Connection, table: str) -> None:
    """Create the markers table named *table* if it is missing."""
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {table} ("
        "  key TEXT PRIMARY KEY,"
        "  value TEXT NOT NULL"
        ")"
    )


def read_marker(conn: sqlite3.Connection, table: str, key: str) -> str | None:
    row = conn.execute(f"SELECT value FROM {table} WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def write_marker(conn: sqlite3.Connection, table: str, key: str, value: str) -> None:
    conn.execute(
        f"INSERT OR REPLACE INTO {table} (key, value) VALUES (?, ?)", (key, value),
    )


def delete_marker(conn: sqlite3.Connection, table: str, key: str) -> None:
    conn.execute(f"DELETE FROM {table} WHERE key = ?", (key,))
