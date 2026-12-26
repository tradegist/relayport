"""Console db env getters — each var is read in exactly one place."""

from pathlib import Path

from relay_core.env import get_env

DEFAULT_CONSOLE_DB_PATH = "/data/config/console.sqlite"

# The name of a console db file without a schema version. One found next to
# the console db is copied into it once (``migration.copy_legacy_console_db``).
LEGACY_CONSOLE_DB_FILE_NAME = "console.db"


def get_console_db_path() -> str:
    """Read CONSOLE_DB_PATH (default: the ``relay-config`` volume)."""
    return get_env("CONSOLE_DB_PATH", default=DEFAULT_CONSOLE_DB_PATH)


def get_legacy_console_db_path(db_path: str | None = None) -> Path:
    """Where a console db without a schema version is looked for.

    Next to the console db (*db_path*, or ``CONSOLE_DB_PATH``).
    """
    return Path(db_path or get_console_db_path()).with_name(LEGACY_CONSOLE_DB_FILE_NAME)
