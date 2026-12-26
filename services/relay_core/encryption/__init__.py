"""Encryption of what the web console stores.

Used with the web console on only: with the flag off no key is read and
nothing here runs.

    key_file.py      the key files as text (standard library only: the CLI
                     reads them too)
    settings.py      where the relay finds the key files
    keys.py          the keys derived from a key file, and loading them
    loaded_key.py    the key this process encrypts with, set once at startup
    stored_value.py  the format of an encrypted value

A key or a decrypted value never goes into a log, an exception message or
an API response.
"""
