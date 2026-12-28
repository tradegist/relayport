"""Console db env getters — each var is read in exactly one place."""

from relay_core.env import get_env

DEFAULT_CONSOLE_DB_PATH = "/data/config/console.sqlite"


def get_console_db_path() -> str:
    """Read CONSOLE_DB_PATH (default: the ``relay-config`` volume)."""
    return get_env("CONSOLE_DB_PATH", default=DEFAULT_CONSOLE_DB_PATH)
