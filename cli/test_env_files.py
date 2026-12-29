"""Tests for ``env_files.py`` and the compose files: no production value may reach
the local stack, and no env file may turn another stack into the local one.

Everything runs in a throwaway project directory with made-up env files, never
on those of the developer.
"""

import argparse
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from dataclasses import replace
from pathlib import Path

from cli import PROJECT_DIR, encryption_key, poll, reset_db, watermark
from cli import test_webhook as webhook_command
from cli.core import compose_invocation, config, set_config
from cli.env_files import LOCAL_COMPOSE_COMMAND, load_env_of_stack, load_local_env, read_env_file

_LOCAL_TEMPLATE = PROJECT_DIR / "env_examples/env.local"
_PRODUCTION = "production-value"
_COMPOSE_FILES = ("docker-compose.yml", "docker-compose.local.yml")
# Tells the relay that it is on the local stack, where made-up fills go to the
# notifiers' own destinations.
_LOCAL_STACK_ARGUMENT = "--local-stack"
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

    def record_calls_of(
        self, function: str, result: object,
    ) -> list[tuple[list[str], dict[str, str]]]:
        """Replace ``subprocess.<function>`` for the rest of the test.

        Returns the list its calls are added to: the command, and the
        environment its process would get.
        """
        calls: list[tuple[list[str], dict[str, str]]] = []

        def record(
            command: list[str], *, env: dict[str, str] | None = None, **_: object,
        ) -> object:
            calls.append((list(command), dict(os.environ if env is None else env)))
            return result

        patcher = unittest.mock.patch(f"subprocess.{function}", side_effect=record)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def assert_one_local_compose_call_without_production_value(
        self, calls: list[tuple[list[str], dict[str, str]]], compose_arguments: list[str],
    ) -> None:
        ((command, environment),) = calls
        self.assertEqual(command[:len(LOCAL_COMPOSE_COMMAND)], list(LOCAL_COMPOSE_COMMAND))
        self.assertEqual(
            command[len(LOCAL_COMPOSE_COMMAND):][:len(compose_arguments)], compose_arguments,
        )
        self.assertEqual(environment["API_TOKEN"], "local-api-token")
        self.assertEqual(
            [name for name, value in environment.items() if _PRODUCTION in value], [],
        )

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

    def test_verbose_poll_tails_the_local_logs_without_a_production_value(self) -> None:
        calls = self.record_calls_of("Popen", unittest.mock.MagicMock())
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        with unittest.mock.patch("urllib.request.urlopen", return_value=response), \
             unittest.mock.patch("time.sleep"), contextlib.redirect_stdout(io.StringIO()):
            poll.run(argparse.Namespace(relay="ibkr", poll_idx="1", verbose=True))
        self.assert_one_local_compose_call_without_production_value(calls, ["logs", "-f"])

    def test_watermark_reset_runs_in_the_local_stack_without_a_production_value(self) -> None:
        calls = self.record_calls_of("run", subprocess.CompletedProcess([], 0))
        with contextlib.redirect_stdout(io.StringIO()):
            watermark.run(argparse.Namespace(relays_flag=None))
        self.assert_one_local_compose_call_without_production_value(
            calls, ["exec", "-T", "relays"],
        )

    def test_reset_db_runs_in_the_local_stack_without_a_production_value(self) -> None:
        calls = self.record_calls_of("run", subprocess.CompletedProcess([], 0))
        with contextlib.redirect_stdout(io.StringIO()):
            reset_db.run(argparse.Namespace(yes=True))
        self.assert_one_local_compose_call_without_production_value(
            calls, ["exec", "-T", "relays"],
        )

    def test_finishing_a_key_change_asks_the_local_relay_without_a_production_value(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            encryption_key.run(argparse.Namespace(env="local", change=False, finish=False))
            calls = self.record_calls_of(
                "run", subprocess.CompletedProcess([], 0, stdout="unused\n"),
            )
            encryption_key.run(argparse.Namespace(env="local", change=False, finish=True))
        self.assert_one_local_compose_call_without_production_value(
            calls, ["exec", "-T", "relays"],
        )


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


class TestLocalStackArgument(unittest.TestCase):
    def test_only_the_local_compose_file_passes_it(self) -> None:
        """On the droplet a made-up fill must never reach a real destination."""
        files = [
            *PROJECT_DIR.glob("docker-compose*.yml"),
            PROJECT_DIR / "services/relay_core/Dockerfile",
        ]
        self.assertGreater(len(files), 4)
        self.assertEqual(
            [file.name for file in files if _LOCAL_STACK_ARGUMENT in file.read_text()],
            ["docker-compose.local.yml"],
        )

    def test_the_rest_of_the_local_command_is_that_of_the_image(self) -> None:
        dockerfile = (PROJECT_DIR / "services/relay_core/Dockerfile").read_text()
        compose_file = (PROJECT_DIR / "docker-compose.local.yml").read_text()
        (image_command,) = re.findall(r"^CMD (\[.*\])$", dockerfile, re.MULTILINE)
        (local_command,) = re.findall(r"^    command: (\[.*\])$", compose_file, re.MULTILINE)
        self.assertEqual(
            json.loads(local_command), [*json.loads(image_command), _LOCAL_STACK_ARGUMENT],
        )


class TestLocalComposeFile(unittest.TestCase):
    def test_every_port_is_published_on_this_machine_only(self) -> None:
        """The template's tokens and password are public."""
        compose_file = (PROJECT_DIR / "docker-compose.local.yml").read_text()
        published_ports = re.findall(r'^\s+- "([^"]*\d+:\d+)"$', compose_file, re.MULTILINE)
        self.assertEqual(len(published_ports), 3)
        for published_port in published_ports:
            self.assertTrue(published_port.startswith("127.0.0.1:"), published_port)


class TestMakefile(unittest.TestCase):
    def test_uses_the_same_compose_command(self) -> None:
        makefile = (PROJECT_DIR / "Makefile").read_text()
        self.assertIn("\nLOCAL_ENV = .env.local\n", makefile)
        (command,) = re.findall(r"^LOCAL_COMPOSE = (.*)$", makefile, re.MULTILINE)
        self.assertEqual(
            command.replace("$(LOCAL_ENV)", ".env.local").split(), list(LOCAL_COMPOSE_COMMAND),
        )


@unittest.skipUnless(shutil.which("make"), "needs make")
class TestMakefileRecipes(EnvFilesTestCase):
    """Runs the recipes of the local targets on the made-up files.

    One program stands in for ``docker`` and for ``$(PYTHON)``: it starts
    nothing, and writes down its arguments and its environment.
    """

    _COMPOSE = " ".join(LOCAL_COMPOSE_COMMAND[1:])
    # Each local target that calls Compose, and how the call starts.
    _COMPOSE_TARGETS: tuple[tuple[tuple[str, ...], str], ...] = (
        (("sync", "ENV=local"), "up -d --force-recreate"),
        (("logs", "ENV=local"), "logs -f relays"),
        (("local-up",), "up -d --build"),
        (("local-down",), "down"),
    )
    # The local targets that only call the CLI.
    _CLI_TARGETS: tuple[tuple[str, ...], ...] = (
        ("poll", "ENV=local"),
        ("reset-db", "ENV=local", "Y=1"),
        ("test-webhook", "ENV=local"),
        ("watermark-reset", "ENV=local"),
        ("encryption-key", "ENV=local"),
    )

    def setUp(self) -> None:
        super().setUp()
        shutil.copy(PROJECT_DIR / "Makefile", self.project_dir)
        self.write_local_env()
        self.records_dir = self.project_dir / "records"
        self.records_dir.mkdir()
        self.stand_in = self.project_dir / "bin" / "docker"
        self.stand_in.parent.mkdir()
        self.stand_in.write_text(
            "#!/bin/sh\n"
            f"record=$(mktemp {shlex.quote(str(self.records_dir / 'XXXXXX'))})\n"
            '{ echo "$*"; env; } > "$record"\n'
        )
        self.stand_in.chmod(0o755)

    def run_make(self, *arguments: str) -> list[str]:
        """Run a make target. Returns what each program it started wrote down."""
        for record in self.records_dir.iterdir():
            record.unlink()
        path = f"{self.stand_in.parent}{os.pathsep}{_DOCKER_ENV.get('PATH', os.defpath)}"
        result = subprocess.run(
            ["make", *arguments, f"PYTHON={self.stand_in}"],
            cwd=self.project_dir, env={"PATH": path}, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return [record.read_text() for record in self.records_dir.iterdir()]

    def compose_call_of(self, records: list[str], compose_arguments: str) -> str:
        """Return the record of the one Compose call that starts with *compose_arguments*."""
        (record,) = [
            record for record in records
            if record.startswith(f"{self._COMPOSE} {compose_arguments}")
        ]
        return record

    def test_no_production_value_reaches_a_program_of_a_local_target(self) -> None:
        for arguments, compose_arguments in self._COMPOSE_TARGETS:
            with self.subTest(target=" ".join(arguments)):
                records = self.run_make(*arguments)
                self.compose_call_of(records, compose_arguments)
                for record in records:
                    self.assertNotIn(_PRODUCTION, record)
        for arguments in self._CLI_TARGETS:
            with self.subTest(target=" ".join(arguments)):
                (record,) = self.run_make(*arguments)
                self.assertTrue(record.startswith(f"-m cli {arguments[0]}"), record)
                # The stack is passed as CLI_ENV, or as --env by encryption-key.
                self.assertRegex(record, r"\A[^\n]* --env local\n|\nCLI_ENV=local\n")
                self.assertNotIn(_PRODUCTION, record)

    def test_no_production_value_reaches_a_program_of_the_dev_session(self) -> None:
        """``npm`` has a stand-in too, which returns at once: the session then ends."""
        shutil.copy(self.stand_in, self.stand_in.parent / "npm")
        (self.project_dir / "services" / "console_ui").mkdir(parents=True)
        self.write_local_env(_LOCAL_TEMPLATE.read_text() + "DEBUG_WEBHOOK_PATH=local-dev\n")
        # CONSOLE_DEPS is emptied so that make does not install the console's packages.
        records = self.run_make("dev", "CONSOLE_DEPS=")
        self.assertIn("\nDEBUG_REPLICAS=1\n", self.compose_call_of(records, "up -d --build"))
        self.compose_call_of(records, "down")
        (npm_record,) = [record for record in records if record.startswith("run dev\n")]
        self.assertIn(f"\nPWD={self.project_dir.resolve() / 'services' / 'console_ui'}\n", npm_record)
        for record in records:
            self.assertNotIn(_PRODUCTION, record)

    def test_default_cli_env_is_read_without_exporting_the_production_files(self) -> None:
        droplet_env = self.project_dir / ".env.droplet"
        droplet_env.write_text(droplet_env.read_text().replace(
            f"DEFAULT_CLI_ENV={_PRODUCTION}", "DEFAULT_CLI_ENV=local",
        ))
        records = self.run_make("sync")
        self.compose_call_of(records, "up -d --force-recreate")
        for record in records:
            self.assertNotIn(_PRODUCTION, record)

    def test_debug_inbox_is_started_from_the_local_file_only(self) -> None:
        """The made-up .env sets DEBUG_WEBHOOK_PATH too."""
        targets_that_start_services = [
            target for target in self._COMPOSE_TARGETS if target[1].startswith("up ")
        ]
        self.assertEqual(len(targets_that_start_services), 2)
        for arguments, compose_arguments in targets_that_start_services:
            with self.subTest(target=" ".join(arguments), debug_webhook_path="set"):
                self.write_local_env(
                    _LOCAL_TEMPLATE.read_text() + "DEBUG_WEBHOOK_PATH=local-dev\n",
                )
                record = self.compose_call_of(self.run_make(*arguments), compose_arguments)
                self.assertIn("\nDEBUG_REPLICAS=1\n", record)
            with self.subTest(target=" ".join(arguments), debug_webhook_path="not set"):
                self.write_local_env()
                record = self.compose_call_of(self.run_make(*arguments), compose_arguments)
                self.assertNotIn("\nDEBUG_REPLICAS=", record)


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


@unittest.skipUnless(_has_docker_compose(), "needs Docker Compose")
class TestStackOfEachComposeCommand(EnvFilesTestCase):
    """Which command Compose starts the relay with. Starts nothing."""

    def setUp(self) -> None:
        super().setUp()
        for file in PROJECT_DIR.glob("docker-compose*.yml"):
            shutil.copy(file, self.project_dir)
        # The worst mistake with env files: .env.local copied to the droplet
        # twice, under its name and over .env, with a line that names the
        # local compose file, and variables that look like the argument.
        copied = _LOCAL_TEMPLATE.read_text() + (
            "COMPOSE_FILE=docker-compose.yml:docker-compose.local.yml\n"
            "LOCAL_STACK=true\n"
            "SHARED_NETWORK=test-net\n"
        )
        for name in (".env", ".env.relays", ".env.local"):
            (self.project_dir / name).write_text(copied)

    def relay_command_of(self, compose_command: list[str]) -> list[str] | None:
        """Return the command that replaces the image's own, None when nothing does."""
        result = subprocess.run(
            [*compose_command, "config", "--format", "json"],
            cwd=self.project_dir, env=_DOCKER_ENV, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        command: list[str] | None = json.loads(result.stdout)["services"]["relays"].get("command")
        return command

    def test_local_stack_gets_the_argument(self) -> None:
        command = self.relay_command_of(list(LOCAL_COMPOSE_COMMAND))
        self.assertIn(_LOCAL_STACK_ARGUMENT, command or [])

    def test_droplet_never_gets_it_whatever_its_env_files_hold(self) -> None:
        for mode, network in (("standalone", ""), ("standalone", "test-net"), ("shared", "test-net")):
            with self.subTest(mode=mode, network=network):
                os.environ.update({"DEPLOY_MODE": mode, "SHARED_NETWORK": network})
                _, file_arguments = compose_invocation()
                self.assertIsNone(
                    self.relay_command_of(["docker", "compose", *shlex.split(file_arguments)]),
                )
