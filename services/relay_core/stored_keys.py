"""Which encryption keys the stored values name.

Read-only, on both database files of the web console, whatever their
version. The start uses it to refuse a wrong key before it writes anything,
and ``previous_key_check`` to tell when a previous key can be deleted.
"""

from pathlib import Path

from relay_core.console_db.all_owners import find_key_ids_of_all_owners
from relay_core.console_db.connection import KEY_ID_MARKER
from relay_core.console_db.connection import MARKERS_TABLE as CONSOLE_MARKERS_TABLE
from relay_core.console_db.settings import get_console_db_path
from relay_core.deliveries.all_owners import (
    find_latest_trade_key_ids_of_all_owners,
    find_payload_key_ids_of_all_owners,
)
from relay_core.deliveries.settings import get_deliveries_db_path
from relay_core.deliveries.trade_queue.all_owners import find_trade_queue_key_ids_of_all_owners
from relay_core.encryption.keys import EncryptionKeys
from relay_core.markers import read_marker
from relay_core.versioned_db import column_names, open_read_only


def find_stored_key_ids() -> set[str]:
    """Return the id of every key that something stored names.

    The encrypted values of both files, and the marker of the console db,
    which names the key even when nothing encrypted is stored. A file that does
    not exist names none.
    """
    key_ids: set[str] = set()
    console_db_path = Path(get_console_db_path())
    if console_db_path.exists():
        with open_read_only(console_db_path) as conn:
            key_ids |= find_key_ids_of_all_owners(conn)
            if column_names(conn, CONSOLE_MARKERS_TABLE):
                marker = read_marker(conn, CONSOLE_MARKERS_TABLE, KEY_ID_MARKER)
                if marker is not None:
                    key_ids.add(marker)
    deliveries_db_path = Path(get_deliveries_db_path())
    if deliveries_db_path.exists():
        with open_read_only(deliveries_db_path) as conn:
            key_ids |= find_payload_key_ids_of_all_owners(conn)
            key_ids |= find_latest_trade_key_ids_of_all_owners(conn)
            key_ids |= find_trade_queue_key_ids_of_all_owners(conn)
    return key_ids


def refuse_unknown_keys(stored_key_ids: set[str], keys: EncryptionKeys) -> None:
    """Stop the start when something was encrypted with a key that is not loaded.

    Raises:
        SystemExit: With what the operator can do.
    """
    if all(keys.find(key_id) is not None for key_id in stored_key_ids):
        return
    raise SystemExit(
        "The web console's databases were encrypted with another key than the one "
        "supplied. Nothing was changed. Put back your copy of the key they were "
        "encrypted with (or supply it as the previous key, for a key change). A local "
        "or test stack keeps its databases when its key file is deleted: restore the "
        "file, or delete that stack's volume. If the key is lost, the stored secrets "
        "cannot be recovered: turning WEB_CONSOLE_ENABLED off keeps trades flowing to "
        "the notifiers defined in env, and the README says which files to move away to "
        "start the web console again"
    )
