"""Tests for the public Caddy's own config files under ``infra/caddy/``."""

import unittest

from cli import PROJECT_DIR

_CADDY_DIR = PROJECT_DIR / "infra" / "caddy"


# The address of the public site block in ``infra/caddy/Caddyfile``.
_PUBLIC_SITE_ADDRESS = "{$SITE_DOMAIN}"
_STRICT_TRANSPORT_SECURITY = 'Strict-Transport-Security "max-age=31536000"'


def _split_words_outside_comment(line: str) -> list[str]:
    """Return the words of a line of a Caddy config, up to its comment."""
    words = line.split()
    comment_start = next(
        (index for index, word in enumerate(words) if word.startswith("#")), len(words),
    )
    return words[:comment_start]


def _find_encode_lines(content: str) -> list[str]:
    """Return the lines of a Caddy config that hold an ``encode`` outside a comment."""
    return [
        line.strip() for line in content.splitlines()
        if "encode" in _split_words_outside_comment(line)
    ]


def _find_site_header_directives(content: str, site_address: str) -> list[list[str]]:
    """Return the ``header`` directives that apply to every answer of a site.

    Each directive is the list of its operations, written as in the file:
    ``-Server``, or ``Name "value"``. A directive inside another block of the
    site (a ``handle``) applies to some answers only and is left out. One with
    a matcher keeps it in its operation, so it never reads as one without.
    """
    directives: list[list[str]] = []
    depth = 0
    operations_of_open_block: list[str] | None = None
    for line in content.splitlines():
        words = _split_words_outside_comment(line)
        if not words:
            continue
        if depth == 0:
            if words == [site_address, "{"]:
                depth = 1
            continue
        if words == ["}"]:
            depth -= 1
            if depth == 0:
                break
            if operations_of_open_block is not None:
                directives.append(operations_of_open_block)
                operations_of_open_block = None
        elif operations_of_open_block is not None:
            operations_of_open_block.append(" ".join(words))
        elif depth == 1 and words[0] == "header":
            if words[-1] == "{":
                operations_of_open_block = []
                depth += 1
            else:
                directives.append([" ".join(words[1:])])
        elif words[-1] == "{":
            depth += 1
    return directives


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


class TestFindSiteHeaderDirectives(unittest.TestCase):
    def test_finds_a_line_and_a_block_of_the_site(self) -> None:
        content = (
            "example.com {\n"
            "\theader -Server # Not for us to tell.\n"
            "\theader {\n"
            '\t\tX-Frame-Options "DENY"\n'
            "\t\t# -Via\n"
            "\t\t-X-Powered-By\n"
            "\t}\n"
            "}\n"
        )
        self.assertEqual(
            _find_site_header_directives(content, "example.com"),
            [["-Server"], ['X-Frame-Options "DENY"', "-X-Powered-By"]],
        )

    def test_skips_what_does_not_apply_to_every_answer_of_the_site(self) -> None:
        content = (
            "{\n\theader -Global\n}\n"
            "other.example.com {\n\theader -Other\n}\n"
            "example.com {\n"
            "\t# header -Comment\n"
            "\thandle /api/* {\n"
            "\t\theader -Nested\n"
            "\t\theader {\n\t\t\t-NestedBlock\n\t\t}\n"
            "\t}\n"
            "\theader @hashed -Matched\n"
            "}\n"
            "header -After\n"
        )
        self.assertEqual(
            _find_site_header_directives(content, "example.com"), [["@hashed -Matched"]],
        )


class TestPublicSiteHeaders(unittest.TestCase):
    def setUp(self) -> None:
        self.directives = _find_site_header_directives(
            (_CADDY_DIR / "Caddyfile").read_text(), _PUBLIC_SITE_ADDRESS,
        )

    def test_browsers_are_told_to_use_https_only(self) -> None:
        """Caddy redirects HTTP to HTTPS and does not add the header by itself.

        For this host only: ``includeSubDomains`` or ``preload`` would bind
        the other projects under the parent domain. In a directive of its own:
        next to a deletion Caddy adds the header only when an answer is
        written, and an error that Caddy answers itself then lacks it.
        """
        self.assertIn([_STRICT_TRANSPORT_SECURITY], self.directives)

    def test_server_header_of_the_services_is_removed(self) -> None:
        """The services name what runs them and its version (``Python/3.x aiohttp/x``)."""
        operations = [operation for directive in self.directives for operation in directive]
        self.assertIn("-Server", operations)
