"""Tests for the commands written in the Makefile itself, not in ``cli/``."""

import re
import unittest

from cli import PROJECT_DIR


class TestComposeCommands(unittest.TestCase):
    def test_every_compose_command_names_its_files(self) -> None:
        """Left out, Compose takes them from a ``COMPOSE_FILE`` line of ``.env``."""
        makefile = (PROJECT_DIR / "Makefile").read_text()
        without_comments = re.sub(r"^#.*$", "", makefile, flags=re.MULTILINE)
        commands = re.findall(r"docker compose [^&|;\n]*", without_comments)
        self.assertTrue(any("logs -f" in command for command in commands), commands)
        for command in commands:
            with self.subTest(command=command):
                self.assertRegex(command, r"^docker compose -f docker-compose\.yml ")
