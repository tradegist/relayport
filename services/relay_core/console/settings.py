"""Web console env getters — each var is read in exactly one place."""

from relay_core.env import get_env, get_env_int

DEFAULT_CONSOLE_DB_PATH = "/data/config/console.db"

# A console password guards every broker credential the console will hold, and
# it is the only thing between the public internet and the console API.
MIN_PASSWORD_LENGTH = 12

DEFAULT_SESSION_HOURS = 24
MAX_SESSION_HOURS = 720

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


def get_console_password() -> str:
    """Read CONSOLE_PASSWORD — required whenever the web console is enabled.

    Raises:
        SystemExit: When the password is missing or shorter than
            ``MIN_PASSWORD_LENGTH`` characters.
    """
    password = get_env("CONSOLE_PASSWORD")
    if not password:
        raise SystemExit(
            "CONSOLE_PASSWORD is required when WEB_CONSOLE_ENABLED is on — "
            "generate one with: openssl rand -base64 24"
        )
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SystemExit(
            f"CONSOLE_PASSWORD is too short ({len(password)} characters) — "
            f"must be at least {MIN_PASSWORD_LENGTH}"
        )
    return password


def get_session_ttl_s() -> int:
    """Read CONSOLE_SESSION_HOURS (default 24) and return it in seconds.

    Raises:
        SystemExit: When the value is not an integer from 1 to 720.
    """
    name, hours = get_env_int(
        "CONSOLE_SESSION_HOURS", default=str(DEFAULT_SESSION_HOURS),
    )
    if hours < 1 or hours > MAX_SESSION_HOURS:
        raise SystemExit(f"Invalid {name}={hours} — must be 1-{MAX_SESSION_HOURS}")
    return hours * 3600


def get_console_db_path() -> str:
    """Read CONSOLE_DB_PATH (default: the ``relay-config`` volume)."""
    return get_env("CONSOLE_DB_PATH", default=DEFAULT_CONSOLE_DB_PATH)
