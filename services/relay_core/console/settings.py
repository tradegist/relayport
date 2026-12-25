"""Web console env getter shared by every feature — the on/off flag.

Each var is read in exactly one place: the admin's login and the session
lifetime in ``auth.settings``, the db path in ``relay_core.console_db.settings``.
"""

from relay_core.env import get_env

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
