"""Tests for ``env_files.py``: no production value may reach the local stack.

Everything runs in a throwaway project directory with made-up env files, never
on those of the developer.
"""

import argparse
import contextlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from dataclasses import replace
from pathlib import Path

from cli import PROJECT_DIR, poll
from cli import test_webhook as webhook_command
from cli.core import config, set_config
from cli.env_files import LOCAL_COMPOSE_COMMAND, load_env_of_stack, load_local_env, read_env_file

_LOCAL_TEMPLATE = PROJECT_DIR / "env_examples/env.local"
_PRODUCTION = "production-value"
_COMPOSE_FILES = ("docker-compose.yml", "docker-compose.local.yml")
# What the docker command needs of the environment, which each test empties.
_DOCKER_ENV = {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}


def _has_docker_compose() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0


def _write_production_env_files(project_dir: Path) -> None:
    """Set every variable of the templates, commented out ones included, to one marker."""
    for name in ("env", "env.relays", "env.droplet"):
        template = (PROJECT_DIR / "env_examples" / name).read_text()
        variables = re.findall(r"^#?([A-Z][A-Z0-9_]*)=", template, re.MULTILINE)
        (project_dir / f".{name}").write_text(
            "".join(f"{variable}={_PRODUCTION}\n" for variable in variables)
        )


class EnvFilesTestCase(unittest.TestCase):
    """A project directory with production env files, and an empty environment."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project_dir = Path(tmp.name)
        self.addCleanup(set_config, config())
        set_config(replace(config(), project_dir=self.project_dir))
        _write_production_env_files(self.project_dir)
        (self.project_dir / "env_examples").mkdir()
        shutil.copy(_LOCAL_TEMPLATE, self.project_dir / "env_examples")
        env = unittest.mock.patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def write_local_env(self, text: str | None = None) -> None:
        """Write .env.local: *text*, or the template."""
        (self.project_dir / ".env.local").write_text(text or _LOCAL_TEMPLATE.read_text())

    def error_of_load_local_env(self) -> str:
        printed = io.StringIO()
        with contextlib.redirect_stderr(printed), self.assertRaises(SystemExit):
            load_local_env()
        return printed.getvalue()


class TestLoadEnvOfStack(EnvFilesTestCase):
    def test_local_loads_only_the_local_file(self) -> None:
        self.write_local_env()
        load_env_of_stack("local")
        self.assertEqual(dict(os.environ), read_env_file(_LOCAL_TEMPLATE))

    def test_prod_does_not_load_the_local_file(self) -> None:
        self.write_local_env("ONLY_LOCAL=1\n")
        load_env_of_stack("prod")
        self.assertEqual(os.environ["API_TOKEN"], _PRODUCTION)
        self.assertNotIn("ONLY_LOCAL", os.environ)


class TestLoadLocalEnv(EnvFilesTestCase):
    def test_missing_file_says_how_to_create_it(self) -> None:
        self.assertIn("cp env_examples/env.local .env.local", self.error_of_load_local_env())

    def test_every_missing_variable_is_named_with_its_template_line(self) -> None:
        self.write_local_env("WEB_CONSOLE_ENABLED=true\n#API_TOKEN=x\nMD_API_TOKEN=\n")
        error = self.error_of_load_local_env()
        self.assertIn("does not set API_TOKEN, MD_API_TOKEN, SITE_DOMAIN, CONSOLE_PASSWORD", error)
        self.assertIn("\n  API_TOKEN=local-api-token\n", error)
        self.assertNotIn(_PRODUCTION, error)

    def test_variable_of_the_shell_does_not_count(self) -> None:
        """It would hide what the next shell lacks."""
        self.write_local_env("MD_API_TOKEN=b\nSITE_DOMAIN=unused\n")
        os.environ["API_TOKEN"] = "exported"
        self.assertIn("does not set API_TOKEN.", self.error_of_load_local_env())

    def test_password_is_not_needed_with_the_web_console_off(self) -> None:
        self.write_local_env("API_TOKEN=a\nMD_API_TOKEN=b\nSITE_DOMAIN=unused\n")
        load_local_env()


class TestLocalCommands(EnvFilesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_local_env()
        os.environ["CLI_ENV"] = "local"

    def test_poll_sends_the_local_token_to_the_local_stack(self) -> None:
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        with unittest.mock.patch("urllib.request.urlopen", return_value=response) as urlopen, \
             contextlib.redirect_stdout(io.StringIO()):
            poll.run(argparse.Namespace(relay="ibkr", poll_idx="1"))
        request = urlopen.call_args.args[0]
        self.assertTrue(request.full_url.startswith("http://localhost:15001/"))
        self.assertEqual(request.get_header("Authorization"), "Bearer local-api-token")

    def test_test_webhook_does_not_send_to_the_production_webhook(self) -> None:
        printed = io.StringIO()
        with unittest.mock.patch("urllib.request.urlopen") as urlopen, \
             contextlib.redirect_stderr(printed), self.assertRaises(SystemExit):
            webhook_command.run(argparse.Namespace(poller="1"))
        urlopen.assert_not_called()
        self.assertIn("TARGET_WEBHOOK_URL is not set in .env.local", printed.getvalue())


class TestLocalTemplate(unittest.TestCase):
    def test_defines_no_notifier_and_no_broker_account(self) -> None:
        """A first start would import the notifier, and poll the account."""
        variables = read_env_file(_LOCAL_TEMPLATE)
        self.assertEqual(variables["RELAYS"], "")
        self.assertEqual(
            [name for name in variables
             if "NOTIFIERS" in name or "WEBHOOK_URL" in name or name.startswith(("IBKR", "KRAKEN"))],
            [],
        )


class TestMakefile(unittest.TestCase):
    def test_uses_the_same_compose_command(self) -> None:
        makefile = (PROJECT_DIR / "Makefile").read_text()
        self.assertIn("\nLOCAL_ENV = .env.local\n", makefile)
        (command,) = re.findall(r"^LOCAL_COMPOSE = (.*)$", makefile, re.MULTILINE)
        self.assertEqual(
            command.replace("$(LOCAL_ENV)", ".env.local").split(), list(LOCAL_COMPOSE_COMMAND),
        )


@unittest.skipUnless(_has_docker_compose(), "needs Docker Compose")
class TestLocalStack(EnvFilesTestCase):
    """What Compose makes of the files. Starts nothing, and needs no running Docker."""

    def test_no_production_value_reaches_a_service(self) -> None:
        for name in _COMPOSE_FILES:
            shutil.copy(PROJECT_DIR / name, self.project_dir)
        self.write_local_env()
        result = subprocess.run(
            [*LOCAL_COMPOSE_COMMAND, "--profile", "*", "config"],
            cwd=self.project_dir, env=_DOCKER_ENV, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(" API_TOKEN: local-api-token", result.stdout)
        self.assertIn(" MD_API_TOKEN: local-md-api-token", result.stdout)
        self.assertNotIn(_PRODUCTION, result.stdout)
