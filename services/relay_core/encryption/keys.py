"""The keys the relay works with, derived from the key files.

The 32 bytes in a key file are never used directly. HKDF derives one key
per use from them, so that no two uses share a key, and an id that names
the key without revealing it.
"""

from dataclasses import dataclass, field
from pathlib import Path

from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .key_file import InvalidKeyFileError, decode_key_text
from .settings import get_key_path, get_previous_key_path

_KEY_ID_LENGTH_BYTES = 8


@dataclass(frozen=True, slots=True)
class EncryptionKey:
    """What is derived from one key file. Its ``repr`` shows the id only."""

    # Names the key in every value it encrypted. Not a secret.
    key_id: str
    # AES-256-GCM key of the stored values.
    value_key: bytes = field(repr=False)
    # HMAC-SHA256 key of the book-trade dedup keys.
    dedup_key: bytes = field(repr=False)
    # HMAC-SHA256 key of the hashes that stand for Google account ids.
    google_account_key: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class EncryptionKeys:
    """The key in use and, during a key change, the one it replaces."""

    current: EncryptionKey
    previous: EncryptionKey | None = None

    def find(self, key_id: str) -> EncryptionKey | None:
        """Return the key with *key_id*, or None when it is neither of the two."""
        for key in (self.current, self.previous):
            if key is not None and key.key_id == key_id:
                return key
        return None


def _derive(secret: bytes, use: str, length: int) -> bytes:
    return HKDF(
        algorithm=SHA256(), length=length, salt=None, info=f"relayport/v1/{use}".encode(),
    ).derive(secret)


def derive_encryption_key(secret: bytes) -> EncryptionKey:
    """Derive what the relay uses from the 32 bytes of a key file."""
    return EncryptionKey(
        key_id=_derive(secret, "key id", _KEY_ID_LENGTH_BYTES).hex(),
        value_key=_derive(secret, "stored values", 32),
        dedup_key=_derive(secret, "book-trade dedup keys", 32),
        google_account_key=_derive(secret, "google account ids", 32),
    )


def _read_key(path: Path, description: str) -> EncryptionKey:
    try:
        return derive_encryption_key(decode_key_text(path.read_text(encoding="utf-8")))
    except InvalidKeyFileError as exc:
        raise SystemExit(f"{description} is not valid: {exc}") from None
    except (OSError, UnicodeDecodeError) as exc:
        # The type only: the message can hold a path or file content.
        raise SystemExit(f"{description} cannot be read ({type(exc).__name__})") from None


def load_encryption_keys() -> EncryptionKeys:
    """Read the key files.

    Raises:
        SystemExit: When the key is missing or either file holds no key, or
            when both hold the same key.
    """
    if not get_key_path().exists():
        raise SystemExit(
            "The encryption key is missing. The web console stores secrets encrypted "
            "and needs it: create it with `make encryption-key`, then run `make sync` "
            "(ENV=local for the local stack). If this deployment had a key, restore "
            "your copy of it instead: a new key cannot read what the old one encrypted"
        )
    current = _read_key(get_key_path(), "The encryption key")
    if not get_previous_key_path().exists():
        return EncryptionKeys(current)
    previous = _read_key(get_previous_key_path(), "The previous encryption key")
    if previous.key_id == current.key_id:
        raise SystemExit(
            "The encryption key and the previous encryption key are the same. For a key "
            "change, supply the old key as the previous one and a new key"
        )
    return EncryptionKeys(current, previous)
