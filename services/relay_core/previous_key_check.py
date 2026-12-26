"""Tells whether the previous encryption key is still needed.

    python -m relay_core.previous_key_check

Run by ``make encryption-key FINISH=1`` in the relays container. Read-only.
Prints one word:

    unused    everything stored names the current key
    used      something stored still names another key

A relay that runs with another key than the one in the key file answers
``used``: the marker in its console db still names that key.
"""

from relay_core.encryption.keys import load_encryption_keys
from relay_core.stored_keys import find_stored_key_ids

UNUSED = "unused"
USED = "used"


def check_previous_key() -> str:
    current_key_id = load_encryption_keys().current.key_id
    return UNUSED if find_stored_key_ids() <= {current_key_id} else USED


if __name__ == "__main__":
    print(check_previous_key())
