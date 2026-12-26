"""Unit tests for the format of an encrypted value."""

import dataclasses

import pytest

from relay_core.encryption import loaded_key
from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.stored_value import (
    DamagedValueError,
    StoredValueError,
    StoredValuePlace,
    UnknownKeyError,
    decrypt_value,
    encrypt_value,
    find_key_id,
    to_current_key,
)
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.owner_id import OwnerId

_KEYS = EncryptionKeys(TEST_KEY)
_PLACE = StoredValuePlace(
    table="notifiers", column="secrets", owner_id=OwnerId("a" * 32), row_key=("n1",),
)
_VALUE = '{"secret":"s3cret-é"}'


def test_value_comes_back_from_the_same_place() -> None:
    stored = encrypt_value(_VALUE, _PLACE, TEST_KEY)
    assert stored.startswith(f"v1:{TEST_KEY.key_id}:")
    assert "s3cret" not in stored
    assert decrypt_value(stored, _PLACE, _KEYS) == _VALUE


def test_same_value_is_encrypted_differently_every_time() -> None:
    assert encrypt_value(_VALUE, _PLACE, TEST_KEY) != encrypt_value(_VALUE, _PLACE, TEST_KEY)


def test_value_stored_by_an_earlier_build_still_decrypts() -> None:
    """Pins the format: changing it makes every deployed value unreadable."""
    stored = (
        "v1:6238ae93331c5646:"
        "ppIZjBVNirOVSc6HVKe11R+4zFllU3OZTY5rzE9OkGcpKnonHL+G0bwZFGD1KLaltR4="
    )
    assert decrypt_value(stored, _PLACE, _KEYS) == _VALUE


@pytest.mark.parametrize("other_place", [
    dataclasses.replace(_PLACE, table="legacy_notifiers"),
    dataclasses.replace(_PLACE, column="settings"),
    dataclasses.replace(_PLACE, owner_id=OwnerId("b" * 32)),
    dataclasses.replace(_PLACE, owner_id=None),
    dataclasses.replace(_PLACE, row_key=("n2",)),
    dataclasses.replace(_PLACE, row_key=("n", "1")),
])
def test_value_read_from_another_place_is_refused(other_place: StoredValuePlace) -> None:
    stored = encrypt_value(_VALUE, _PLACE, TEST_KEY)
    with pytest.raises(DamagedValueError):
        decrypt_value(stored, other_place, _KEYS)


def test_value_of_another_key_is_refused() -> None:
    with pytest.raises(UnknownKeyError):
        decrypt_value(encrypt_value(_VALUE, _PLACE, OTHER_KEY), _PLACE, _KEYS)


def test_value_relabelled_with_the_loaded_key_is_refused() -> None:
    stored = encrypt_value(_VALUE, _PLACE, OTHER_KEY)
    relabelled = stored.replace(OTHER_KEY.key_id, TEST_KEY.key_id)
    with pytest.raises(DamagedValueError):
        decrypt_value(relabelled, _PLACE, _KEYS)


@pytest.mark.parametrize("stored", [
    "", "v1:", _VALUE, "v2:aa:bb", f"v1:{TEST_KEY.key_id}", f"v1:{TEST_KEY.key_id}:",
    f"v1:{TEST_KEY.key_id}:AAAA", f"v1:{TEST_KEY.key_id}:%%%",
    f"v1:{TEST_KEY.key_id}:é",
])
def test_anything_else_is_damaged_and_never_returned(stored: str) -> None:
    with pytest.raises(DamagedValueError) as caught:
        decrypt_value(stored, _PLACE, _KEYS)
    assert "s3cret" not in str(caught.value)
    # Nor in what a traceback would print.
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


def test_one_changed_character_is_damaged() -> None:
    stored = encrypt_value(_VALUE, _PLACE, TEST_KEY)
    position = len(stored) - 10
    changed = stored[:position] + ("A" if stored[position] != "A" else "B") + stored[position + 1:]
    with pytest.raises(DamagedValueError):
        decrypt_value(changed, _PLACE, _KEYS)


def test_text_that_cannot_be_encoded_is_reported_without_it() -> None:
    with pytest.raises(StoredValueError) as caught:
        encrypt_value("s3cret\ud800", _PLACE, TEST_KEY)
    assert "s3cret" not in str(caught.value)


def test_find_key_id() -> None:
    assert find_key_id(encrypt_value(_VALUE, _PLACE, TEST_KEY)) == TEST_KEY.key_id
    assert find_key_id(_VALUE) is None


class TestToCurrentKey:
    _CHANGING = EncryptionKeys(OTHER_KEY, TEST_KEY)

    def test_value_of_the_previous_key_is_encrypted_with_the_current_one(self) -> None:
        stored = encrypt_value(_VALUE, _PLACE, TEST_KEY)
        renewed = to_current_key(stored, _PLACE, self._CHANGING, accepts_plaintext=False)
        assert decrypt_value(renewed, _PLACE, EncryptionKeys(OTHER_KEY)) == _VALUE

    def test_value_of_the_current_key_is_checked_and_kept(self) -> None:
        stored = encrypt_value(_VALUE, _PLACE, OTHER_KEY)
        assert to_current_key(stored, _PLACE, self._CHANGING, accepts_plaintext=False) == stored
        moved = dataclasses.replace(_PLACE, row_key=("n2",))
        with pytest.raises(DamagedValueError):
            to_current_key(stored, moved, self._CHANGING, accepts_plaintext=False)

    def test_plaintext_is_encrypted_only_when_it_is_expected(self) -> None:
        encrypted = to_current_key(_VALUE, _PLACE, _KEYS, accepts_plaintext=True)
        assert decrypt_value(encrypted, _PLACE, _KEYS) == _VALUE
        with pytest.raises(DamagedValueError):
            to_current_key(_VALUE, _PLACE, _KEYS, accepts_plaintext=False)


def test_no_loaded_key_is_a_programming_error() -> None:
    loaded_key._reset()
    with pytest.raises(RuntimeError, match="No encryption key is loaded"):
        loaded_key.get_loaded_key()
