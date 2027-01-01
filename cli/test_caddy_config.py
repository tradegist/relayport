"""Tests for the public Caddy's own config files under ``infra/caddy/``."""

import unittest

from cli import PROJECT_DIR

_CADDY_DIR = PROJECT_DIR / "infra" / "caddy"


def _find_encode_lines(content: str) -> list[str]:
    """Return the lines of a Caddy config that hold an ``encode`` outside a comment."""
    lines = []
    for line in content.splitlines():
        words = line.split()
        comment_start = next(
            (index for index, word in enumerate(words) if word.startswith("#")), len(words),
        )
        if "encode" in words[:comment_start]:
            lines.append(line.strip())
    return lines


class TestFindEncodeLines(unittest.TestCase):
    def test_finds_the_directive_at_any_depth(self) -> None:
        content = "encode\nhandle /console/api/* {\n\tencode zstd gzip\n}\n"
        self.assertEqual(_find_encode_lines(content), ["encode", "encode zstd gzip"])

    def test_skips_a_comment_and_a_longer_word(self) -> None:
        content = (
            "# No `encode` here.\n# encode gzip\nredir /a /b # encode\n"
            "header X-Encoded encoded\n"
        )
        self.assertEqual(_find_encode_lines(content), [])


class TestPublicCaddyNeverCompresses(unittest.TestCase):
    def test_no_config_file_has_an_encode_directive(self) -> None:
        """A compressed API answer gives away the secrets it holds by its size (BREACH)."""
        config_files = [_CADDY_DIR / "Caddyfile", *sorted(_CADDY_DIR.rglob("*.caddy"))]
        self.assertIn(_CADDY_DIR / "sites" / "console.caddy", config_files)
        for path in config_files:
            with self.subTest(file=str(path.relative_to(PROJECT_DIR))):
                self.assertEqual(_find_encode_lines(path.read_text()), [])
