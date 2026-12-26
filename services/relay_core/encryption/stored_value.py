"""The format of an encrypted value in a database column.

    v1:<key id>:<base64 of nonce + ciphertext + tag>

AES-256-GCM with a new random nonce for every write. The place a value is
stored at (table, column, owner, row) is authenticated with it, so a value
copied to another place does not decrypt.
"""

import base64
import binascii
import json
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from relay_core.owner_id import OwnerId

from .keys import EncryptionKey, EncryptionKeys

_FORMAT = "v1"
_PREFIX = f"{_FORMAT}:"
_NONCE_LENGTH_BYTES = 12


class StoredValueError(Exception):
    """A value cannot be encrypted or read back.

    The message never holds the value, decrypted or not.
    """


class DamagedValueError(StoredValueError):
    """A value names the right key and still does not decrypt.

    It was changed, cut off, or moved from another place.
    """


class UnknownKeyError(StoredValueError):
    """A value was encrypted with a key that is not loaded."""


@dataclass(frozen=True, slots=True)
class StoredValuePlace:
    """Where a value is stored. Part of what is authenticated."""

    table: str
    column: str
    # None only for a notifier that waits for its owner (console_db.migration).
    owner_id: OwnerId | None
    # The columns that identify the row, next to its owner.
    row_key: tuple[str, ...]


def _associated_data(key_id: str, place: StoredValuePlace) -> bytes:
    # JSON, so that no two places give the same bytes whatever the ids hold.
    return json.dumps(
        [_FORMAT, key_id, place.table, place.column, place.owner_id, list(place.row_key)],
    ).encode("ascii")


def is_encrypted(stored: str) -> bool:
    return stored.startswith(_PREFIX)


def _split(stored: str) -> tuple[str, str]:
    """Return ``(key id, base64 text)`` of an encrypted value."""
    parts = stored.split(":")
    if len(parts) != 3 or parts[0] != _FORMAT:
        raise DamagedValueError("it is not in the format of an encrypted value")
    return parts[1], parts[2]


def find_key_id(stored: str) -> str | None:
    """Return the id of the key *stored* was encrypted with.

    None when it is not encrypted, or too damaged to tell.
    """
    try:
        return _split(stored)[0]
    except DamagedValueError:
        return None


def encrypt_value(plaintext: str, place: StoredValuePlace, key: EncryptionKey) -> str:
    """Encrypt *plaintext* for *place*.

    Raises:
        StoredValueError: When it cannot be encoded or encrypted.
    """
    nonce = os.urandom(_NONCE_LENGTH_BYTES)
    try:
        ciphertext = AESGCM(key.value_key).encrypt(
            nonce, plaintext.encode("utf-8"), _associated_data(key.key_id, place),
        )
    except (ValueError, OverflowError) as exc:
        raise StoredValueError(f"it cannot be encrypted ({type(exc).__name__})") from None
    encoded = base64.b64encode(nonce + ciphertext).decode("ascii")
    return f"{_PREFIX}{key.key_id}:{encoded}"


def decrypt_value(stored: str, place: StoredValuePlace, keys: EncryptionKeys) -> str:
    """Decrypt a value read from *place*.

    A value that is not encrypted is refused, never returned as it is.

    Raises:
        UnknownKeyError: When it names a key that is not in *keys*.
        DamagedValueError: When it does not decrypt under the key it names.
    """
    key_id, encoded = _split(stored)
    key = keys.find(key_id)
    if key is None:
        raise UnknownKeyError("it was encrypted with a key that is not loaded")
    try:
        data = base64.b64decode(encoded, validate=True)
        plaintext = AESGCM(key.value_key).decrypt(
            data[:_NONCE_LENGTH_BYTES], data[_NONCE_LENGTH_BYTES:],
            _associated_data(key_id, place),
        )
        return plaintext.decode("utf-8")
    except (binascii.Error, InvalidTag, ValueError):
        raise DamagedValueError("it does not decrypt") from None


def to_current_key(
    stored: str, place: StoredValuePlace, keys: EncryptionKeys, *, accepts_plaintext: bool,
) -> str:
    """Return *stored* encrypted with the current key.

    A value already encrypted with it is checked and returned as it is.
    *accepts_plaintext* is for a file from before values were encrypted:
    anywhere else, a plaintext value is refused.

    Raises:
        UnknownKeyError, DamagedValueError: See ``decrypt_value``.
    """
    if accepts_plaintext and not is_encrypted(stored):
        return encrypt_value(stored, place, keys.current)
    plaintext = decrypt_value(stored, place, keys)
    if find_key_id(stored) == keys.current.key_id:
        return stored
    return encrypt_value(plaintext, place, keys.current)
