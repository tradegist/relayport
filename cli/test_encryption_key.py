"""Tests for the encryption key files (``encryption_key_files.py``) and the
``encryption-key`` command."""

import argparse
import base64
import contextlib
import hashlib
import io
import os
import stat
import subprocess
import tempfile
import unittest
import unittest.mock
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from cli import encryption_key
from cli.core import config, set_config
from cli.encryption_key_files import (
    KEY_DIRS,
    check_droplet_key,
    find_key_files_to_push,
    key_path,
    previous_key_path,
    read_droplet_key_digest,
)
from relay_core.encryption.key_file import decode_key_text

_IP = "1.2.3.4"
_FIRST_KEY = bytes(range(32))
_SECOND_KEY = bytes(range(32, 64))
_THIRD_KEY = bytes(range(64, 96))


def _digest(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()


class KeyFilesTestCase(unittest.TestCase):
    """Runs in a throwaway project directory with the web console on."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(set_config, config())
        set_config(replace(config(), project_dir=Path(tmp.name)))
        (Path(tmp.name) / ".env").write_text("")
        env = unittest.mock.patch.dict(
            os.environ, {"WEB_CONSOLE_ENABLED": "true", "DROPLET_IP": _IP}, clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        self.output = io.StringIO()
        for redirect in (
            contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output),
        ):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)

    def write_key(self, path: Path, key: bytes) -> None:
        path.parent.mkdir(exist_ok=True)
        path.write_text(base64.b64encode(key).decode())
        path.chmod(0o600)

    def read_key(self, path: Path) -> bytes:
        return decode_key_text(path.read_text())

    def error_of(self, function: Callable[[], object]) -> str:
        """Call *function*, expect it to exit, and return what it printed.

        No key may appear in it, whatever the error.
        """
        self.output.seek(0)
        self.output.truncate()
        with self.assertRaises(SystemExit):
            function()
        printed = self.output.getvalue()
        for key in (_FIRST_KEY, _SECOND_KEY, _THIRD_KEY):
            self.assertNotIn(base64.b64encode(key).decode(), printed)
            self.assertNotIn(_digest(key), printed)
        return printed


class TestFindKeyFilesToPush(KeyFilesTestCase):
    def test_nothing_is_pushed_and_no_key_is_needed_with_the_web_console_off(self) -> None:
        for value in ("", "false"):
            with self.subTest(value=value), \
                 unittest.mock.patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": value}):
                self.assertEqual(find_key_files_to_push(), [])

    def test_key(self) -> None:
        self.write_key(key_path("prod"), _FIRST_KEY)
        self.assertEqual(find_key_files_to_push(), ["encryption_key"])

    def test_previous_key_goes_before_the_new_one(self) -> None:
        self.write_key(previous_key_path("prod"), _FIRST_KEY)
        self.write_key(key_path("prod"), _SECOND_KEY)
        self.assertEqual(
            find_key_files_to_push(), ["encryption_key.previous", "encryption_key"],
        )

    def test_missing_key_exits(self) -> None:
        # The key of another stack does not count.
        self.write_key(key_path("local"), _FIRST_KEY)
        self.assertIn(".secrets/encryption_key does not exist",
                      self.error_of(find_key_files_to_push))

    def test_file_that_is_not_a_key_exits(self) -> None:
        self.write_key(key_path("prod"), _FIRST_KEY[:16])
        self.assertIn("it holds 16 bytes", self.error_of(find_key_files_to_push))

    def test_key_that_other_users_can_open_exits(self) -> None:
        for mode in (0o640, 0o604, 0o620):
            with self.subTest(mode=oct(mode)):
                self.write_key(key_path("prod"), _FIRST_KEY)
                key_path("prod").chmod(mode)
                self.assertIn("other users", self.error_of(find_key_files_to_push))

    def test_previous_key_equal_to_the_key_exits(self) -> None:
        self.write_key(key_path("prod"), _FIRST_KEY)
        self.write_key(previous_key_path("prod"), _FIRST_KEY)
        self.assertIn("hold the same key", self.error_of(find_key_files_to_push))


class TestCheckDropletKey(KeyFilesTestCase):
    def _check(self, droplet_digest: str | None) -> None:
        with unittest.mock.patch(
            "cli.encryption_key_files.read_droplet_key_digest", return_value=droplet_digest,
        ):
            check_droplet_key(_IP, True)

    def test_droplet_without_a_key_or_with_the_same_one_passes(self) -> None:
        self.write_key(key_path("prod"), _FIRST_KEY)
        self._check(None)
        self._check(_digest(_FIRST_KEY))

    def test_droplet_with_another_key_exits(self) -> None:
        self.write_key(key_path("prod"), _FIRST_KEY)
        self.assertIn("another encryption key", self.error_of(
            lambda: self._check(_digest(_SECOND_KEY))))

    def test_during_a_key_change_the_droplet_may_have_either_key_but_no_third(self) -> None:
        self.write_key(previous_key_path("prod"), _FIRST_KEY)
        self.write_key(key_path("prod"), _SECOND_KEY)
        self._check(_digest(_FIRST_KEY))
        self._check(_digest(_SECOND_KEY))
        self.assertIn("another encryption key", self.error_of(
            lambda: self._check(_digest(_THIRD_KEY))))


class TestReadDropletKeyDigest(KeyFilesTestCase):
    """Runs the real remote command in a local shell, on a directory standing
    in for the droplet's."""

    def setUp(self) -> None:
        super().setUp()
        self.droplet_key = key_path("prod")

        def run_locally(
            ip: str, command: str, **_: object,
        ) -> subprocess.CompletedProcess[str]:
            command = command.replace(config().remote_dir, str(config().project_dir))
            return subprocess.run(
                ["sh", "-c", command], check=True, capture_output=True, text=True,
                env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
            )

        patcher = unittest.mock.patch("cli.encryption_key_files.ssh_cmd", side_effect=run_locally)
        self.ssh_cmd = patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_file(self) -> None:
        self.assertIsNone(read_droplet_key_digest(_IP))

    def test_key(self) -> None:
        self.write_key(self.droplet_key, _FIRST_KEY)
        self.assertEqual(read_droplet_key_digest(_IP), _digest(_FIRST_KEY))

    def test_file_that_is_not_a_key_can_be_replaced(self) -> None:
        for content in ("", "not base64!", base64.b64encode(_FIRST_KEY[:16]).decode()):
            with self.subTest(content=content):
                self.droplet_key.parent.mkdir(exist_ok=True)
                self.droplet_key.write_text(content)
                self.assertIsNone(read_droplet_key_digest(_IP))

    def test_failed_connection_is_not_a_droplet_without_a_key(self) -> None:
        self.ssh_cmd.side_effect = subprocess.CalledProcessError(255, ["ssh"])
        with self.assertRaises(subprocess.CalledProcessError):
            read_droplet_key_digest(_IP)

    def test_unexpected_answer_is_not_a_droplet_without_a_key(self) -> None:
        for answer in ("", "sh: sha256sum: not found", "Welcome\nabsent"):
            with self.subTest(answer=answer):
                self.ssh_cmd.side_effect = None
                self.ssh_cmd.return_value = subprocess.CompletedProcess([], 0, stdout=answer)
                self.assertIn("unexpected answer", self.error_of(
                    lambda: read_droplet_key_digest(_IP)))


class TestEncryptionKeyCommand(KeyFilesTestCase):
    def _run(self, stack: str = "prod", *, change: bool = False, finish: bool = False) -> None:
        encryption_key.run(argparse.Namespace(env=stack, change=change, finish=finish))

    def test_creates_a_key_only_its_owner_can_read_and_does_not_print_it(self) -> None:
        for stack in KEY_DIRS:
            with self.subTest(stack=stack):
                self._run(stack)
                path = key_path(stack)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
                self.assertEqual(len(self.read_key(path)), 32)
                self.assertNotIn(path.read_text().strip(), self.output.getvalue())
                self.assertEqual([file.name for file in path.parent.iterdir()], [path.name])

    def test_two_keys_differ(self) -> None:
        self._run("prod")
        self._run("local")
        self.assertNotEqual(self.read_key(key_path("prod")), self.read_key(key_path("local")))

    def test_existing_key_is_never_overwritten(self) -> None:
        self.write_key(key_path("prod"), _FIRST_KEY)
        self.assertIn("never overwritten", self.error_of(self._run))
        self.assertEqual(self.read_key(key_path("prod")), _FIRST_KEY)

    def test_local_and_e2e_keys_need_no_env_file(self) -> None:
        (config().project_dir / ".env").unlink()
        for stack in ("local", "e2e"):
            with self.subTest(stack=stack):
                self._run(stack)
                self.assertTrue(key_path(stack).exists())

    def test_change_keeps_the_old_key_as_the_previous_one(self) -> None:
        self.write_key(key_path("prod"), _FIRST_KEY)
        self._run(change=True)
        self.assertEqual(self.read_key(previous_key_path("prod")), _FIRST_KEY)
        self.assertNotEqual(self.read_key(key_path("prod")), _FIRST_KEY)

    def test_change_is_refused_while_another_one_is_not_finished(self) -> None:
        """A second change would drop the only key that reads the stored values."""
        self.write_key(previous_key_path("prod"), _FIRST_KEY)
        self.write_key(key_path("prod"), _SECOND_KEY)
        self.assertIn("not finished", self.error_of(lambda: self._run(change=True)))
        self.assertEqual(self.read_key(previous_key_path("prod")), _FIRST_KEY)
        self.assertEqual(self.read_key(key_path("prod")), _SECOND_KEY)

    def test_change_without_a_key_exits(self) -> None:
        self.assertIn("no key to change", self.error_of(lambda: self._run(change=True)))


class TestFinishKeyChange(KeyFilesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_key(previous_key_path("prod"), _FIRST_KEY)
        self.write_key(key_path("prod"), _SECOND_KEY)
        self.droplet_digest: str | None = _digest(_SECOND_KEY)
        self.relay_answer = "unused\n"
        self.removed_on_droplet = False
        self.has_local_previous_key = True

    def _finish(self) -> None:
        def ask_relay(ip: str, command: str, **_: object) -> subprocess.CompletedProcess[str]:
            self.assertIn("exec -T relays python -m relay_core.previous_key_check", command)
            return subprocess.CompletedProcess([], 0, stdout=self.relay_answer)

        def remove(ip: str) -> None:
            # Removed there first: a crash in between can be finished later.
            self.assertEqual(previous_key_path("prod").exists(), self.has_local_previous_key)
            self.removed_on_droplet = True

        with unittest.mock.patch("cli.encryption_key.ssh_cmd", side_effect=ask_relay), \
             unittest.mock.patch("cli.encryption_key.read_droplet_key_digest",
                                 side_effect=lambda _: self.droplet_digest), \
             unittest.mock.patch("cli.encryption_key.remove_droplet_previous_key",
                                 side_effect=remove):
            encryption_key.run(argparse.Namespace(env="prod", change=False, finish=True))

    def _assert_kept(self, message: str) -> None:
        self.assertIn(message, self.error_of(self._finish))
        self.assertFalse(self.removed_on_droplet)
        self.assertEqual(self.read_key(previous_key_path("prod")), _FIRST_KEY)

    def test_unused_previous_key_is_deleted_on_both_sides(self) -> None:
        self._finish()
        self.assertTrue(self.removed_on_droplet)
        self.assertFalse(previous_key_path("prod").exists())
        self.assertEqual(self.read_key(key_path("prod")), _SECOND_KEY)
        self.assertIn("Deleted the previous key", self.output.getvalue())

    def test_without_a_previous_key_no_deletion_is_reported(self) -> None:
        previous_key_path("prod").unlink()
        self.has_local_previous_key = False
        self._finish()
        # The droplet may still hold one, so it is removed there all the same.
        self.assertTrue(self.removed_on_droplet)
        self.assertNotIn("Deleted", self.output.getvalue())
        self.assertIn("no key change to finish", self.output.getvalue())
        self.assertEqual(self.read_key(key_path("prod")), _SECOND_KEY)

    def test_kept_while_the_relay_uses_it(self) -> None:
        self.relay_answer = "used\n"
        self._assert_kept("still uses the previous key")

    def test_kept_when_the_relay_gives_another_answer(self) -> None:
        for answer in ("", "something unused"):
            with self.subTest(answer=answer):
                self.relay_answer = answer
                self._assert_kept("unexpected answer")

    def test_kept_when_the_droplet_does_not_have_the_new_key(self) -> None:
        for digest in (None, _digest(_FIRST_KEY)):
            with self.subTest(digest=digest):
                self.droplet_digest = digest
                self._assert_kept("does not have the new key yet")

    def test_kept_when_the_local_relay_cannot_be_asked(self) -> None:
        self.write_key(previous_key_path("local"), _FIRST_KEY)
        self.write_key(key_path("local"), _SECOND_KEY)
        (config().project_dir / ".env.local").write_text(
            "API_TOKEN=a\nMD_API_TOKEN=b\nSITE_DOMAIN=unused\nCONSOLE_PASSWORD=c\n"
        )
        with unittest.mock.patch(
            "cli.encryption_key.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["docker"]),
        ):
            error = self.error_of(lambda: encryption_key.run(
                argparse.Namespace(env="local", change=False, finish=True)))
        self.assertIn("could not be asked", error)
        self.assertTrue(previous_key_path("local").exists())
