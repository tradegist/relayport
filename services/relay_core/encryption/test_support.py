"""Shared helpers for tests of what is stored encrypted.

Named ``test_*`` so that it stays out of the Docker image like every other
test file. It holds no tests.
"""

import base64
from pathlib import Path

from relay_core.encryption.keys import EncryptionKey, derive_encryption_key

TEST_SECRET = b"k" * 32
OTHER_SECRET = b"o" * 32

TEST_KEY: EncryptionKey = derive_encryption_key(TEST_SECRET)
OTHER_KEY: EncryptionKey = derive_encryption_key(OTHER_SECRET)


def write_key_file(path: Path, secret: bytes = TEST_SECRET) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(base64.b64encode(secret).decode("ascii") + "\n")
    path.chmod(0o600)
