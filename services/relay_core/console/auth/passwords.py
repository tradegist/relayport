"""Password hashing for web console users — Argon2id.

Every function here runs Argon2 once: about 19 MiB of memory and tens of
milliseconds of CPU. They block, so call them from a worker thread, and on
the sign-in path only through ``sign_in_limits.PasswordCheckQueue``, which caps how
many run at once.
"""

import logging

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

log = logging.getLogger("console.auth.passwords")

# OWASP's minimum Argon2id configuration (Password Storage Cheat Sheet):
# 19 MiB of memory, 2 passes, 1 lane. The library's default profile
# (64 MiB, 3 passes, 4 lanes) is too heavy for a 1-CPU droplet, where a
# sign-in is a request anyone can send. The parameters are stored in each
# hash, so changing them here keeps existing hashes valid:
# ``is_hash_outdated`` then reports them for re-hashing.
_HASHER = PasswordHasher(
    time_cost=2,
    memory_cost=19 * 1024,  # KiB
    parallelism=1,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


def hash_password(password: str) -> str:
    """Return a salted Argon2id hash of *password*, parameters included."""
    return _HASHER.hash(password)


def is_password_correct(password: str, password_hash: str) -> bool:
    """Tell whether *password* is the one *password_hash* was made from.

    A stored hash that cannot be parsed never matches: a damaged row must
    not sign anyone in.
    """
    try:
        return _HASHER.verify(password_hash, password)
    except VerificationError:
        return False
    except InvalidHashError:
        # The stored value is never logged.
        log.error("Console: a stored password hash is not a valid Argon2 hash")
        return False


def is_hash_outdated(password_hash: str) -> bool:
    """Tell whether *password_hash* was made with other parameters than today's."""
    return _HASHER.check_needs_rehash(password_hash)
