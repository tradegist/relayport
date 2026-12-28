"""Deliveries db — the latest trade of each relay and source.

A user who writes code for the user code sandbox needs to see what a trade
really holds: ``raw`` differs per broker, and per source of one broker. So
the relay keeps, for each relay, the latest trade it sent from each source.
One row per owner, relay and source, replaced by the next trade.

A trade holds account data. It is stored encrypted, its size is limited, and
only its owner can read it. The owner can turn the keeping off for a relay,
which deletes what is stored for it.

Made-up trades (development only) are kept with ``is_made_up``, for a relay
that receives no others. A real trade always replaces a made-up one, never
the other way round.

The tables are part of the deliveries db: ``store.py`` creates them, and
opens the file. The jobs over every owner's rows are in ``all_owners.py``.
"""

import json
import logging
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass, field

from pydantic import ValidationError

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.loaded_key import get_loaded_key
from relay_core.encryption.stored_value import (
    StoredValueError,
    StoredValuePlace,
    decrypt_value,
    encrypt_value,
)
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import overwrite_deleted_content
from shared import Trade

log = logging.getLogger("deliveries.latest_trades")

# As a request to the user code sandbox counts it. The 25 trades that fit in
# one run then stay under the 1 MB that fits in one request.
MAX_TRADE_BYTES = 32 * 1024


class TradeTooLargeError(Exception):
    """A trade is over ``MAX_TRADE_BYTES``. The message holds nothing of it."""


@dataclass(frozen=True, slots=True)
class LatestTrade:
    """The latest trade that one relay sent from one source."""

    relay_id: RelayId
    # Unix time of the execution. 0 when the trade does not say.
    executed_at: int
    # From the development-only fake-fill route.
    is_made_up: bool
    trade: Trade = field(repr=False)


def create_latest_trades_schema(conn: sqlite3.Connection) -> None:
    """Create the tables that are missing. Does not commit."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS latest_trades ("
        "  owner_id TEXT NOT NULL,"
        "  relay_id TEXT NOT NULL,"
        "  source TEXT NOT NULL,"
        "  executed_at INTEGER NOT NULL,"
        "  is_made_up INTEGER NOT NULL,"
        "  trade TEXT NOT NULL,"
        "  PRIMARY KEY (owner_id, relay_id, source)"
        ")"
    )
    # A relay without a row keeps its latest trades.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS latest_trade_settings ("
        "  owner_id TEXT NOT NULL,"
        "  relay_id TEXT NOT NULL,"
        "  keeps_latest_trade INTEGER NOT NULL,"
        "  PRIMARY KEY (owner_id, relay_id)"
        ")"
    )


def trade_place(owner_id: OwnerId, relay_id: RelayId, source: str) -> StoredValuePlace:
    """Where the latest trade of one relay and source is stored."""
    return StoredValuePlace(
        table="latest_trades", column="trade", owner_id=owner_id, row_key=(relay_id, source),
    )


def _to_limited_json(trade: Trade) -> str:
    """Return *trade* as a request to the user code sandbox holds it.

    Raises:
        TradeTooLargeError: When it is over ``MAX_TRADE_BYTES``.
    """
    # ASCII with escapes, so that one character is one byte.
    trade_json = json.dumps(json.loads(trade.model_dump_json()))
    if len(trade_json) > MAX_TRADE_BYTES:
        raise TradeTooLargeError(
            f"it needs {len(trade_json)} bytes, and at most {MAX_TRADE_BYTES} are kept"
        )
    return trade_json


class OwnedLatestTrades:
    """The latest trades of one owner's relays, and whether each relay keeps them.

    Every statement names ``owner_id``, bound to the owner given here. A
    caller cannot reach another owner's rows through it, whatever relay id it
    passes.
    """

    def __init__(self, conn: sqlite3.Connection, owner_id: OwnerId) -> None:
        self._conn = conn
        self._owner_id = owner_id
        self._key = get_loaded_key()

    def record_trade(
        self, relay_id: RelayId, trade: Trade, *, executed_at: int, is_made_up: bool,
    ) -> bool:
        """Keep *trade* when it is the latest of its relay and source.

        Returns False when it was not kept: the owner turned the keeping off,
        or the stored trade was executed later, or is real while this one is
        made up. The setting is read by the statement that writes, so a trade
        that is recorded while it is turned off leaves nothing behind.

        Raises:
            TradeTooLargeError: The stored trade stays.
            StoredValueError: When it cannot be encrypted.
        """
        stored_trade = encrypt_value(
            _to_limited_json(trade), trade_place(self._owner_id, relay_id, trade.source),
            self._key,
        )
        overwrite_deleted_content(self._conn)
        cursor = self._conn.execute(
            "INSERT INTO latest_trades"
            " (owner_id, relay_id, source, executed_at, is_made_up, trade)"
            " SELECT ?, ?, ?, ?, ?, ?"
            " WHERE NOT EXISTS ("
            "  SELECT 1 FROM latest_trade_settings"
            "  WHERE owner_id = ? AND relay_id = ? AND keeps_latest_trade = 0"
            " )"
            " ON CONFLICT (owner_id, relay_id, source) DO UPDATE SET"
            "  executed_at = excluded.executed_at,"
            "  is_made_up = excluded.is_made_up,"
            "  trade = excluded.trade"
            " WHERE excluded.is_made_up < latest_trades.is_made_up"
            "  OR (excluded.is_made_up = latest_trades.is_made_up"
            "   AND excluded.executed_at >= latest_trades.executed_at)",
            (
                self._owner_id, relay_id, trade.source, executed_at, int(is_made_up),
                stored_trade, self._owner_id, relay_id,
            ),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def list_latest_trades(self) -> list[LatestTrade]:
        """Return the latest trades of every relay of the owner, newest first.

        One that cannot be read is left out and logged by its relay and source.
        """
        latest_trades: list[LatestTrade] = []
        for relay_id, source, executed_at, is_made_up, stored_trade in self._conn.execute(
            "SELECT relay_id, source, executed_at, is_made_up, trade FROM latest_trades"
            " WHERE owner_id = ? ORDER BY executed_at DESC, relay_id, source",
            (self._owner_id,),
        ):
            try:
                trade = Trade.model_validate_json(decrypt_value(
                    stored_trade, trade_place(self._owner_id, RelayId(relay_id), source),
                    EncryptionKeys(self._key),
                ))
            except (StoredValueError, ValidationError) as exc:
                # The type only: a validation error quotes the trade.
                log.error(
                    "[%s] The latest trade from %s cannot be read (%s)",
                    relay_id, source, type(exc).__name__,
                )
                continue
            latest_trades.append(LatestTrade(
                relay_id=RelayId(relay_id), executed_at=executed_at,
                is_made_up=bool(is_made_up), trade=trade,
            ))
        return latest_trades

    def find_relays_keeping_none(self) -> set[RelayId]:
        """Return the relays for which the owner turned the keeping off."""
        return {
            RelayId(relay_id)
            for (relay_id,) in self._conn.execute(
                "SELECT relay_id FROM latest_trade_settings"
                " WHERE owner_id = ? AND keeps_latest_trade = 0",
                (self._owner_id,),
            )
        }

    def set_keeps_latest_trade(self, relay_id: RelayId, keeps_latest_trade: bool) -> None:
        """Turn the keeping on or off for a relay. Off deletes what is stored for it."""
        overwrite_deleted_content(self._conn)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "INSERT INTO latest_trade_settings (owner_id, relay_id, keeps_latest_trade)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT (owner_id, relay_id)"
                " DO UPDATE SET keeps_latest_trade = excluded.keeps_latest_trade",
                (self._owner_id, relay_id, int(keeps_latest_trade)),
            )
            if not keeps_latest_trade:
                self._conn.execute(
                    "DELETE FROM latest_trades WHERE owner_id = ? AND relay_id = ?",
                    (self._owner_id, relay_id),
                )
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()

    def delete_trades_of_other_relays(self, relay_ids: Collection[RelayId]) -> int:
        """Delete the trades of every relay of the owner but *relay_ids*.

        Returns how many. Whether a relay keeps its latest trades stays
        stored: a relay that comes back finds the owner's choice.
        """
        overwrite_deleted_content(self._conn)
        placeholders = ", ".join("?" for _ in relay_ids)
        cursor = self._conn.execute(
            "DELETE FROM latest_trades"
            f" WHERE owner_id = ? AND relay_id NOT IN ({placeholders})",
            (self._owner_id, *relay_ids),
        )
        self._conn.commit()
        return cursor.rowcount
