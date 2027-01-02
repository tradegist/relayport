"""Env getters of the console's sign-in — the admin's login, the session lifetime.

Each var is read in exactly one place. Imports nothing but the env helpers,
so the CLI can validate these without loading the hashing library.
"""

from relay_core.env import get_env, get_env_int

# A console password guards every broker credential the console will hold, and
# it is the only thing between the public internet and the console API.
# 15 is NIST SP 800-63B-4's minimum for a password used without a second factor.
MIN_PASSWORD_LENGTH = 15

# Upper bound on what is ever hashed: a sign-in is an unauthenticated request.
MAX_PASSWORD_LENGTH = 256

DEFAULT_ADMIN_SIGN_IN_NAME = "admin"

MAX_ADMIN_SIGN_IN_NAME_LENGTH = 64

DEFAULT_SESSION_HOURS = 24

MAX_SESSION_HOURS = 720


def get_admin_sign_in_name() -> str:
    """Read CONSOLE_USER (default ``admin``) — the name the admin signs in with.

    Returned in lower case: sign-in names are compared without regard to case.
    An ``@`` is refused because every other user signs in with an email
    address, so the admin's name can never be mistaken for one of theirs.

    Raises:
        SystemExit: When the name contains ``@``, white space or a control
            character, or is longer than ``MAX_ADMIN_SIGN_IN_NAME_LENGTH``.
    """
    name = get_env("CONSOLE_USER", default=DEFAULT_ADMIN_SIGN_IN_NAME)
    # The value is never echoed: someone may have put an email address there.
    if "@" in name:
        raise SystemExit(
            "Invalid CONSOLE_USER — must not contain '@' "
            "(it is a user name, not an email address)"
        )
    if any(char.isspace() or not char.isprintable() for char in name):
        raise SystemExit(
            "Invalid CONSOLE_USER — must not contain spaces or control characters"
        )
    if len(name) > MAX_ADMIN_SIGN_IN_NAME_LENGTH:
        raise SystemExit(
            f"CONSOLE_USER is too long ({len(name)} characters) — "
            f"must be at most {MAX_ADMIN_SIGN_IN_NAME_LENGTH}"
        )
    return name.lower()


def get_console_password() -> str:
    """Read CONSOLE_PASSWORD — required whenever the web console is enabled.

    It is the admin's password. The relay stores only an Argon2id hash of it.
    An error gives neither the password nor its length, only the limit.

    Raises:
        SystemExit: When the password is missing, shorter than
            ``MIN_PASSWORD_LENGTH`` or longer than ``MAX_PASSWORD_LENGTH``
            characters.
    """
    password = get_env("CONSOLE_PASSWORD")
    if not password:
        raise SystemExit(
            "CONSOLE_PASSWORD is required when WEB_CONSOLE_ENABLED is on — "
            "generate one with: openssl rand -base64 24"
        )
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SystemExit(
            f"CONSOLE_PASSWORD is too short — must be at least {MIN_PASSWORD_LENGTH} characters"
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise SystemExit(
            f"CONSOLE_PASSWORD is too long — must be at most {MAX_PASSWORD_LENGTH} characters"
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
