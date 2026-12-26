"""The key this process encrypts stored values with.

Read from its file once at startup (``console_dbs.prepare_console_dbs``)
and kept for the life of the process, like the relay context. The stores
that hold secrets take it from here, so no caller has to pass it and none
can forget to.
"""

from .keys import EncryptionKey

_loaded_key: EncryptionKey | None = None


def set_loaded_key(key: EncryptionKey) -> None:
    global _loaded_key
    _loaded_key = key


def get_loaded_key() -> EncryptionKey:
    """Return the key in use.

    Raises:
        RuntimeError: When none was loaded: with the web console off, or
            before the startup step that reads it.
    """
    if _loaded_key is None:
        raise RuntimeError(
            "No encryption key is loaded — prepare_console_dbs() loads it at startup, "
            "with the web console on"
        )
    return _loaded_key


def _reset() -> None:
    """Forget the key (tests only)."""
    global _loaded_key
    _loaded_key = None
