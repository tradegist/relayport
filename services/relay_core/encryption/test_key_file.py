"""Unit tests for the text of a key file."""

import base64

import pytest

from relay_core.encryption.key_file import (
    InvalidKeyFileError,
    decode_key_text,
    generate_key_text,
)


def test_generated_key_decodes_to_32_bytes_and_is_new_every_time() -> None:
    first, second = generate_key_text(), generate_key_text()
    assert len(decode_key_text(first)) == 32
    assert decode_key_text(first) != decode_key_text(second)


def test_white_space_around_the_key_is_ignored() -> None:
    text = generate_key_text()
    assert decode_key_text(f"  {text}\r\n") == decode_key_text(text)


@pytest.mark.parametrize("text", [
    "", "\n", "not base64!", "clé",
    base64.b64encode(b"x" * 31).decode(), base64.b64encode(b"x" * 33).decode(),
])
def test_anything_else_is_refused_without_showing_it(text: str) -> None:
    with pytest.raises(InvalidKeyFileError) as caught:
        decode_key_text(text)
    if text.strip():
        assert text.strip() not in str(caught.value)
