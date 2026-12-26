"""Book-trade dedup keys, stored as keyed hashes.

An adapter's book-trade key holds the account id and the trade's price and
volume. With the web console on, the engines get it as an HMAC of the relay
id and the key instead, so the dedup db holds nothing readable. Two fills
with one key still match, which is all the dedup needs.

A stored row is then ``{relay_id}:bt:{poll|ws}:h1:{hash}``. Turning the web
console off or on, or changing the encryption key, makes the keys of the
last hours unknown: a book trade that one engine sent just before can then
be sent once more by the other. It is never lost.
"""

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Callable, Iterator

from relay_core.encryption.keys import EncryptionKey
from relay_core.relay_id import RelayId
from shared import Fill

_HASH_PREFIX = "h1:"


def hash_book_trade_key(relay_id: RelayId, book_trade_key: str, key: EncryptionKey) -> str:
    """Return what is stored in place of *book_trade_key*."""
    message = json.dumps([relay_id, book_trade_key]).encode("ascii")
    return _HASH_PREFIX + hmac.new(key.dedup_key, message, hashlib.sha256).hexdigest()


def with_hashed_book_trade_key(
    build_key: Callable[[Fill], str | None], relay_id: RelayId, key: EncryptionKey,
) -> Callable[[Fill], str | None]:
    """Wrap an adapter's ``book_trade_key`` so that it returns the hash.

    None stays None: the fill is not a book trade.
    """
    def build_hashed_key(fill: Fill) -> str | None:
        book_trade_key = build_key(fill)
        if book_trade_key is None:
            return None
        return hash_book_trade_key(relay_id, book_trade_key, key)

    return build_hashed_key


def _list_plaintext_rows(conn: sqlite3.Connection) -> Iterator[tuple[str, str]]:
    """Yield ``(exec_id, exec_id_without_key)`` of the rows not hashed yet.

    Whatever their relay: a relay that is not configured today can come back.
    """
    for (exec_id,) in conn.execute(
        "SELECT exec_id FROM processed_fills"
        " WHERE exec_id LIKE '%:bt:poll:%' OR exec_id LIKE '%:bt:ws:%'",
    ).fetchall():
        parts = exec_id.split(":", 3)
        if (
            len(parts) == 4 and parts[1] == "bt" and parts[2] in ("poll", "ws")
            and not parts[3].startswith(_HASH_PREFIX)
        ):
            yield exec_id, ":".join(parts[:3])


def has_plaintext_book_trade_keys(conn: sqlite3.Connection) -> bool:
    return next(_list_plaintext_rows(conn), None) is not None


def hash_stored_book_trade_keys(conn: sqlite3.Connection, key: EncryptionKey) -> int:
    """Replace every plaintext book-trade row with its hashed one.

    One transaction. A row keeps its ``processed_at``, so it stays
    consumable for as long as before; if the hashed row exists already, the
    newer time wins. Returns how many rows were replaced.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        replaced_count = 0
        for exec_id, row_prefix in _list_plaintext_rows(conn):
            relay_id = RelayId(exec_id.split(":", 1)[0])
            book_trade_key = exec_id.removeprefix(f"{row_prefix}:")
            conn.execute(
                "INSERT INTO processed_fills (exec_id, processed_at)"
                " SELECT ?, processed_at FROM processed_fills WHERE exec_id = ?"
                " ON CONFLICT (exec_id) DO UPDATE SET"
                "  processed_at = MAX(processed_at, excluded.processed_at)",
                (f"{row_prefix}:{hash_book_trade_key(relay_id, book_trade_key, key)}", exec_id),
            )
            conn.execute("DELETE FROM processed_fills WHERE exec_id = ?", (exec_id,))
            replaced_count += 1
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return replaced_count
