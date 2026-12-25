"""Web console env getters shared by every feature.

Each var is read in exactly one place. The admin's login and the session
lifetime are read in ``auth.settings``.
"""

from relay_core.env import get_env

DEFAULT_CONSOLE_DB_PATH = "/data/config/console.db"

_TRUE = ("1", "true", "yes")

_FALSE = ("0", "false", "no", "")


def is_web_console_enabled() -> bool:
    """Read WEB_CONSOLE_ENABLED (default: off).

    When on, notifiers come from the console's config store instead of env
    vars, and the console API is served.

    Raises:
        SystemExit: When the value is not a recognised boolean.
    """
    raw = get_env("WEB_CONSOLE_ENABLED").lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise SystemExit(
        f"Invalid WEB_CONSOLE_ENABLED={raw!r} — must be true/false (or 1/0, yes/no)"
    )


def get_console_db_path() -> str:
    """Read CONSOLE_DB_PATH (default: the ``relay-config`` volume)."""
    return get_env("CONSOLE_DB_PATH", default=DEFAULT_CONSOLE_DB_PATH)
