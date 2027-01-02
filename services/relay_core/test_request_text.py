"""Unit tests for the bytes of text that came with a request."""

import unittest

from relay_core.request_text import encode_request_text


class TestEncodeRequestText(unittest.TestCase):
    def test_plain_text_is_its_utf8_bytes(self) -> None:
        self.assertEqual(encode_request_text("Bearer tok\u00e9n"), "Bearer tok\u00e9n".encode())

    def test_never_raises(self) -> None:
        """aiohttp gives the first of these for a header with the byte 0xE9."""
        for text in ("ab\udce9", "ab\ud800", "ab\udc00"):
            with self.subTest(text=ascii(text)):
                with self.assertRaises(UnicodeEncodeError):
                    text.encode()
                self.assertIsInstance(encode_request_text(text), bytes)

    def test_different_texts_give_different_bytes(self) -> None:
        texts = ["\u00e9", "\udce9", "\ud800", "\udc00", "e", "\ufffd"]
        self.assertEqual(len({encode_request_text(text) for text in texts}), len(texts))
