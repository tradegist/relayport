"""Deliveries db env getters — each var is read in exactly one place."""

from pathlib import Path

from relay_core.env import get_env, get_env_int

DEFAULT_DELIVERIES_DB_PATH = "/data/config/deliveries.sqlite"

# The name of a deliveries db file without a schema version. One found next
# to the deliveries db is copied into it once
# (``migration.migrate_legacy_deliveries_db``).
LEGACY_DELIVERIES_DB_FILE_NAME = "deliveries.db"

DEFAULT_RETENTION_DAYS = 30

# Seconds to wait before each retry of a delivery that reached some
# notifiers but not this one: 1 min, 5 min, 15 min, 1 h, 6 h.
DEFAULT_RETRY_DELAYS_S: tuple[int, ...] = (60, 300, 900, 3600, 21600)
MAX_RETRY_COUNT = 20

_RETRY_DELAYS_VAR = "DELIVERY_RETRY_DELAYS_S"
# Disables delivery retries: a failed delivery is recorded as failed at once.
_NO_RETRIES = "none"


def get_deliveries_db_path() -> str:
    """Read DELIVERIES_DB_PATH (default: the ``relay-config`` volume)."""
    return get_env("DELIVERIES_DB_PATH", default=DEFAULT_DELIVERIES_DB_PATH)


def get_legacy_deliveries_db_path(db_path: str | None = None) -> Path:
    """Where a deliveries db without a schema version is looked for.

    Next to the deliveries db (*db_path*, or ``DELIVERIES_DB_PATH``).
    """
    return Path(db_path or get_deliveries_db_path()).with_name(
        LEGACY_DELIVERIES_DB_FILE_NAME,
    )


def get_delivery_retention_days() -> int:
    """Read DELIVERY_RETENTION_DAYS (default 30).

    Raises:
        SystemExit: When the value is not an integer of at least 1.
    """
    name, days = get_env_int(
        "DELIVERY_RETENTION_DAYS", default=str(DEFAULT_RETENTION_DAYS),
    )
    if days < 1:
        raise SystemExit(f"Invalid {name}={days} — must be >= 1")
    return days


def get_delivery_retry_delays_s() -> tuple[int, ...]:
    """Read DELIVERY_RETRY_DELAYS_S (default ``60,300,900,3600,21600``).

    Comma-separated seconds to wait before each retry; the number of
    entries is the number of retries. ``none`` disables retries.

    Raises:
        SystemExit: When the value is not ``none`` or a list of 1 to 20
            whole seconds, each at least 1.
    """
    raw = get_env(_RETRY_DELAYS_VAR)
    if not raw:
        return DEFAULT_RETRY_DELAYS_S
    if raw.lower() == _NO_RETRIES:
        return ()
    try:
        delays = tuple(int(part.strip()) for part in raw.split(","))
    except ValueError:
        raise SystemExit(
            f"Invalid {_RETRY_DELAYS_VAR}={raw!r} — must be comma-separated "
            f"whole seconds (e.g. 60,300,900) or {_NO_RETRIES!r}"
        ) from None
    if any(delay < 1 for delay in delays):
        raise SystemExit(
            f"Invalid {_RETRY_DELAYS_VAR}={raw!r} — every delay must be >= 1"
        )
    if len(delays) > MAX_RETRY_COUNT:
        raise SystemExit(
            f"Invalid {_RETRY_DELAYS_VAR}={raw!r} — must list at most {MAX_RETRY_COUNT} delays"
        )
    return delays
