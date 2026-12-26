"""Encryption env getters — each var is read in exactly one place."""

from pathlib import Path

from relay_core.env import get_env

from .key_file import KEY_FILE_NAME, PREVIOUS_KEY_FILE_NAME

# The directory docker-compose.yml mounts into the relays container only.
DEFAULT_KEY_DIR = "/run/relayport-secrets"


def get_key_path() -> Path:
    """Read ENCRYPTION_KEY_PATH (default: the mounted key file)."""
    return Path(get_env("ENCRYPTION_KEY_PATH", default=f"{DEFAULT_KEY_DIR}/{KEY_FILE_NAME}"))


def get_previous_key_path() -> Path:
    """Where the previous key is looked for: next to the key."""
    return get_key_path().with_name(PREVIOUS_KEY_FILE_NAME)
