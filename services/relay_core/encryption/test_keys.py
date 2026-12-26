"""Unit tests for deriving and loading the encryption keys."""

from pathlib import Path

import pytest

from relay_core.encryption.key_file import KEY_FILE_NAME, PREVIOUS_KEY_FILE_NAME
from relay_core.encryption.keys import EncryptionKeys, derive_encryption_key, load_encryption_keys
from relay_core.encryption.test_support import (
    OTHER_KEY,
    OTHER_SECRET,
    TEST_KEY,
    TEST_SECRET,
    write_key_file,
)


@pytest.fixture
def key_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ENCRYPTION_KEY_PATH", str(tmp_path / KEY_FILE_NAME))
    return tmp_path


def test_derived_values_are_pinned() -> None:
    """Deployed databases name this id and hold values under these keys."""
    key = derive_encryption_key(b"a" * 32)
    assert key.key_id == "cb05dad2079751b6"
    assert key == derive_encryption_key(b"a" * 32)


def test_each_use_has_its_own_key_and_none_is_the_secret() -> None:
    values = {TEST_KEY.value_key, TEST_KEY.dedup_key, TEST_SECRET, bytes.fromhex(TEST_KEY.key_id)}
    assert len(values) == 4


def test_repr_shows_the_id_only() -> None:
    text = repr(EncryptionKeys(TEST_KEY, OTHER_KEY))
    assert TEST_KEY.key_id in text
    assert "value_key" not in text
    assert "dedup_key" not in text


def test_current_key_alone(key_dir: Path) -> None:
    write_key_file(key_dir / KEY_FILE_NAME)
    assert load_encryption_keys() == EncryptionKeys(TEST_KEY)


def test_previous_key_next_to_it(key_dir: Path) -> None:
    write_key_file(key_dir / KEY_FILE_NAME)
    write_key_file(key_dir / PREVIOUS_KEY_FILE_NAME, OTHER_SECRET)
    assert load_encryption_keys() == EncryptionKeys(TEST_KEY, OTHER_KEY)


def test_missing_key_says_how_to_create_or_restore_it(key_dir: Path) -> None:
    with pytest.raises(SystemExit, match="make encryption-key") as caught:
        load_encryption_keys()
    assert "restore" in str(caught.value)
    assert str(key_dir) not in str(caught.value)


@pytest.mark.parametrize("name", [KEY_FILE_NAME, PREVIOUS_KEY_FILE_NAME])
def test_invalid_file_is_refused_without_its_content(key_dir: Path, name: str) -> None:
    write_key_file(key_dir / KEY_FILE_NAME)
    (key_dir / name).write_text("not-a-key-but-maybe-secret")
    with pytest.raises(SystemExit, match="encryption key is not valid") as caught:
        load_encryption_keys()
    assert "maybe-secret" not in str(caught.value)


def test_file_that_cannot_be_read_is_reported_without_its_path(key_dir: Path) -> None:
    (key_dir / KEY_FILE_NAME).mkdir()
    with pytest.raises(SystemExit, match="cannot be read") as caught:
        load_encryption_keys()
    assert str(key_dir) not in str(caught.value)


def test_same_key_twice_is_refused(key_dir: Path) -> None:
    write_key_file(key_dir / KEY_FILE_NAME)
    write_key_file(key_dir / PREVIOUS_KEY_FILE_NAME)
    with pytest.raises(SystemExit, match="are the same"):
        load_encryption_keys()
