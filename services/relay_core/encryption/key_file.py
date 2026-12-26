"""The text of a key file: 32 random bytes in base64.

Standard library only: the CLI creates and checks these files too.
"""

import base64
import binascii
import secrets

KEY_LENGTH_BYTES = 32

KEY_FILE_NAME = "encryption_key"
# The key that was in use before a key change, supplied next to the new one.
PREVIOUS_KEY_FILE_NAME = f"{KEY_FILE_NAME}.previous"


class InvalidKeyFileError(Exception):
    """A key file does not hold a key. The message never shows its content."""


def generate_key_text() -> str:
    """Return the content of a new key file."""
    return base64.b64encode(secrets.token_bytes(KEY_LENGTH_BYTES)).decode("ascii") + "\n"


def decode_key_text(text: str) -> bytes:
    """Return the key held by a key file's *text*. White space around it is ignored.

    Raises:
        InvalidKeyFileError: When it is not 32 bytes in base64.
    """
    try:
        key = base64.b64decode(text.strip().encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError):
        raise InvalidKeyFileError("it is not base64") from None
    if len(key) != KEY_LENGTH_BYTES:
        raise InvalidKeyFileError(
            f"it holds {len(key)} bytes, and a key has {KEY_LENGTH_BYTES}"
        )
    return key
