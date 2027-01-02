"""Tests for cli/__init__.py: the web console bundle build, the pre-sync
checks of the console's env, and the CLI env.

The CLI's own environment holds every secret from .env once ``load_env()``
has run, and Vite embeds any ``VITE_*`` variable in the public bundle, so the
build must only ever see the variables npm and Node need.
"""

import contextlib
import os
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from cli import (
    CONSOLE_BUNDLE_DIR,
    _build_console_bundle,
    _build_env,
    _compose_profiles,
    _pre_sync_hook,
    call_relayport_api,
    get_cli_env,
)
from cli.core import load_env

# Variables `_build_env` keeps: some of its exact names, and both npm prefixes.
_BUILD_TOOLING_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/home/test",
    "LANG": "en_US.UTF-8",
    "HTTPS_PROXY": "http://proxy.example.com:3128",
    "npm_config_cache": "/home/test/.npm",
    "NPM_CONFIG_LOGLEVEL": "warn",
}

# What `load_env()` adds from the env files, plus a variable Vite would publish.
_SECRET_ENV = {
    "API_TOKEN": "api-token-value",
    "WEBHOOK_SECRET": "webhook-secret-value",
    "CONSOLE_PASSWORD": "console-password-value",
    "DO_API_TOKEN": "do-token-value",
    "VITE_API_TOKEN": "vite-value",
}

_GOOGLE_CLIENT_ENV = {"GOOGLE_OAUTH_CLIENT_ID": "id", "GOOGLE_OAUTH_CLIENT_SECRET": "client-secret"}
_GOOGLE_ENV = {**_GOOGLE_CLIENT_ENV, "CONSOLE_PUBLIC_URL": "https://trade.example.com"}
# Each makes the relay refuse to start.
_BAD_GOOGLE_ENVS = {
    **{name: {**_GOOGLE_ENV, name: "  "} for name in _GOOGLE_ENV},
    "a localhost address": {**_GOOGLE_ENV, "CONSOLE_PUBLIC_URL": "http://localhost:5173"},
}


class TestBuildEnv(unittest.TestCase):
    def test_keeps_only_the_build_tooling_variables(self) -> None:
        with unittest.mock.patch.dict(
            os.environ, {**_BUILD_TOOLING_ENV, **_SECRET_ENV}, clear=True
        ):
            self.assertEqual(_build_env(), _BUILD_TOOLING_ENV)

    def test_drops_names_that_only_start_like_a_kept_one(self) -> None:
        # Kept names match exactly; only npm settings match by prefix.
        lookalikes = {
            "PATH_TO_KEY": "x",
            "HOME_API_TOKEN": "x",
            "NPM_TOKEN": "x",
            "npm_token": "x",
        }
        with unittest.mock.patch.dict(os.environ, lookalikes, clear=True):
            self.assertEqual(_build_env(), {})


class TestBuildConsoleBundle(unittest.TestCase):
    def test_runs_npm_without_secrets_or_vite_variables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp)
            bundle_dir = project_dir / CONSOLE_BUNDLE_DIR
            bundle_dir.mkdir(parents=True)
            (bundle_dir / "index.html").write_text("<!doctype html>")
            with (
                unittest.mock.patch.dict(
                    os.environ, {**_BUILD_TOOLING_ENV, **_SECRET_ENV}, clear=True
                ),
                unittest.mock.patch("cli.PROJECT_DIR", project_dir),
                unittest.mock.patch("cli.shutil.which", return_value="/usr/bin/npm"),
                unittest.mock.patch(
                    "cli.subprocess.run", return_value=subprocess.CompletedProcess([], 0)
                ) as run,
            ):
                _build_console_bundle()

        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [["npm", "ci"], ["npm", "run", "build"]],
        )
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"], _BUILD_TOOLING_ENV)


class TestComposeProfiles(unittest.TestCase):
    def _profiles(self, **env_vars: str) -> str:
        with unittest.mock.patch.dict(os.environ, env_vars, clear=True):
            return _compose_profiles()

    def test_none_with_the_web_console_off(self) -> None:
        self.assertEqual(self._profiles(), "")
        self.assertEqual(self._profiles(**_GOOGLE_CLIENT_ENV), "")

    def test_console_alone_without_a_google_client(self) -> None:
        self.assertEqual(self._profiles(WEB_CONSOLE_ENABLED="true"), "console")

    def test_console_and_user_code_sandbox_with_a_google_client(self) -> None:
        self.assertEqual(
            self._profiles(WEB_CONSOLE_ENABLED="true", **_GOOGLE_ENV), "console,user-code-sandbox",
        )

    def test_incomplete_google_settings_stop_the_command(self) -> None:
        """Every command that starts services reads the profiles first, ``resume`` included."""
        for name, google_env in _BAD_GOOGLE_ENVS.items():
            with self.subTest(name=name), \
                 unittest.mock.patch("cli.die", side_effect=SystemExit) as die, \
                 self.assertRaises(SystemExit):
                self._profiles(WEB_CONSOLE_ENABLED="true", **google_env)
            self.assertNotIn("client-secret", die.call_args.args[0])

    def test_google_client_is_read_from_env_relays(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp)
            (project_dir / ".env").write_text(
                "WEB_CONSOLE_ENABLED=true\nCONSOLE_PUBLIC_URL=https://trade.example.com\n"
            )
            (project_dir / ".env.relays").write_text(
                "".join(f"{name}={value}\n" for name, value in _GOOGLE_CLIENT_ENV.items())
            )
            config = unittest.mock.Mock(project_dir=project_dir)
            with (
                unittest.mock.patch.dict(os.environ, {}, clear=True),
                unittest.mock.patch("cli.core._config", config),
            ):
                load_env()
                self.assertEqual(_compose_profiles(), "console,user-code-sandbox")


class TestPreSyncHookWithTheWebConsoleOn(unittest.TestCase):
    """The relay refuses to boot with an invalid admin login, so sync must not push one."""

    def _run(self, **env_vars: str) -> unittest.mock.MagicMock:
        """Run the hook with the console on; return the mock standing in for ``die``."""
        env = {"WEB_CONSOLE_ENABLED": "true", **env_vars}
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch("cli.die", side_effect=SystemExit) as die, \
             unittest.mock.patch("cli._env_notifier_import_warnings", return_value=[]), \
             contextlib.suppress(SystemExit):  # the stand-in for die() exits like the real one
            _pre_sync_hook()
        return die

    def test_valid_login_passes(self) -> None:
        self._run(CONSOLE_PASSWORD="a-long-enough-password").assert_not_called()
        self._run(
            CONSOLE_PASSWORD="a-long-enough-password", CONSOLE_USER="operator",
        ).assert_not_called()

    def test_missing_password_stops_the_sync(self) -> None:
        die = self._run()
        die.assert_called_once()
        self.assertIn("CONSOLE_PASSWORD is required", die.call_args.args[0])

    def test_password_shorter_than_15_characters_stops_the_sync(self) -> None:
        """12 to 14 characters were accepted before users existed."""
        die = self._run(CONSOLE_PASSWORD="fourteen-chars")
        die.assert_called_once()
        self.assertIn("at least 15", die.call_args.args[0])
        self.assertNotIn("fourteen-chars", die.call_args.args[0])

    def test_invalid_user_name_stops_the_sync(self) -> None:
        die = self._run(
            CONSOLE_PASSWORD="a-long-enough-password", CONSOLE_USER="admin@example.com",
        )
        die.assert_called_once()
        self.assertIn("CONSOLE_USER", die.call_args.args[0])

    def _warnings(self, **env_vars: str) -> list[str]:
        env = {
            "WEB_CONSOLE_ENABLED": "true", "CONSOLE_PASSWORD": "a-long-enough-password",
            **env_vars,
        }
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch("cli._env_notifier_import_warnings", return_value=[]):
            return _pre_sync_hook()

    def test_incomplete_google_settings_stop_the_sync(self) -> None:
        for name, google_env in _BAD_GOOGLE_ENVS.items():
            with self.subTest(name=name):
                die = self._run(CONSOLE_PASSWORD="a-long-enough-password", **google_env)
                die.assert_called_once()
                self.assertNotIn("client-secret", die.call_args.args[0])

    def test_google_settings_on_the_sites_domain_pass(self) -> None:
        self.assertEqual(self._warnings(SITE_DOMAIN="Trade.example.com", **_GOOGLE_ENV), [])
        self.assertEqual(self._warnings(**_GOOGLE_ENV), [])
        self.assertEqual(self._warnings(SITE_DOMAIN="trade.example.com"), [])

    def test_console_on_another_domain_is_a_warning(self) -> None:
        (warning,) = self._warnings(SITE_DOMAIN="other.example.com", **_GOOGLE_ENV)
        self.assertIn("CONSOLE_PUBLIC_URL is not on SITE_DOMAIN", warning)

    def test_login_is_not_checked_with_the_web_console_off(self) -> None:
        with unittest.mock.patch.dict(
            os.environ, {"CONSOLE_USER": "admin@example.com", "GOOGLE_OAUTH_CLIENT_ID": "id"},
            clear=True,
        ), unittest.mock.patch("cli.die", side_effect=SystemExit) as die, \
             unittest.mock.patch("cli.validate_notifier_env"):
            _pre_sync_hook()
        die.assert_not_called()


class TestPreSyncHookRefusesSecretsThatCouldBeGuessed(unittest.TestCase):
    """Nothing slows down whoever tries tokens or debug inbox paths against the droplet."""

    _LONG = "0123456789abcdef0123456789abcdef"

    def _run(self, **env_vars: str) -> unittest.mock.MagicMock:
        """Run the hook with the console off; return the mock standing in for ``die``."""
        with unittest.mock.patch.dict(os.environ, env_vars, clear=True), \
             unittest.mock.patch("cli.die", side_effect=SystemExit) as die, \
             unittest.mock.patch("cli.validate_notifier_env"), \
             contextlib.suppress(SystemExit):  # the stand-in for die() exits like the real one
            _pre_sync_hook()
        return die

    def test_long_values_pass(self) -> None:
        self._run(
            API_TOKEN=self._LONG, MD_API_TOKEN=self._LONG, DEBUG_WEBHOOK_PATH=self._LONG,
        ).assert_not_called()

    def test_value_that_is_not_set_is_not_looked_at(self) -> None:
        self._run(API_TOKEN=self._LONG, DEBUG_WEBHOOK_PATH=" ").assert_not_called()

    def test_short_value_stops_the_sync_without_giving_it_or_its_length(self) -> None:
        for name in ("API_TOKEN", "MD_API_TOKEN", "DEBUG_WEBHOOK_PATH"):
            with self.subTest(name=name):
                env = {
                    "API_TOKEN": self._LONG, "MD_API_TOKEN": self._LONG,
                    name: "short-and-easy-to-guess-0123456",
                }
                die = self._run(**env)
                die.assert_called_once()
                message = die.call_args.args[0]
                self.assertIn(f"{name} is shorter than 32 characters", message)
                self.assertNotIn("31", message)
                self.assertNotIn("short-and-easy", message)

    def test_checked_with_the_web_console_on_too(self) -> None:
        die = self._run(
            WEB_CONSOLE_ENABLED="true", CONSOLE_PASSWORD="a-long-enough-password",
            DEBUG_WEBHOOK_PATH="abcdef",
        )
        die.assert_called_once()
        message = die.call_args.args[0]
        self.assertIn("DEBUG_WEBHOOK_PATH is shorter than 32 characters", message)
        self.assertNotIn("6", message)


class TestGetCliEnv(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project_dir = Path(tmp.name)

    def _get(self, **env_vars: str) -> str:
        """Call the getter in a throwaway project directory, and check it loads nothing."""
        config = unittest.mock.Mock(project_dir=self.project_dir)
        with unittest.mock.patch.dict(os.environ, env_vars, clear=True), \
             unittest.mock.patch("cli.core._config", config):
            cli_env = get_cli_env()
            self.assertEqual(dict(os.environ), env_vars)
        return cli_env

    def test_default_is_read_from_the_env_files(self) -> None:
        for name in (".env", ".env.droplet"):
            with self.subTest(name=name):
                path = self.project_dir / name
                path.write_text("API_TOKEN=production\nDEFAULT_CLI_ENV=local\n")
                self.assertEqual(self._get(), "local")
                self.assertEqual(self._get(CLI_ENV="prod"), "prod")
                path.unlink()

    def test_defaults_to_prod(self) -> None:
        self.assertEqual(self._get(), "prod")

    def test_default_cli_env_is_used(self) -> None:
        self.assertEqual(self._get(DEFAULT_CLI_ENV="local"), "local")

    def test_cli_env_wins_over_the_default(self) -> None:
        self.assertEqual(self._get(CLI_ENV="local", DEFAULT_CLI_ENV="prod"), "local")

    def test_value_is_stripped(self) -> None:
        self.assertEqual(self._get(CLI_ENV=" local "), "local")

    def test_unknown_value_exits_and_names_the_variable(self) -> None:
        """A typo must not fall through to the droplet."""
        for name in ("CLI_ENV", "DEFAULT_CLI_ENV"):
            with self.subTest(name=name), self.assertRaises(SystemExit) as raised:
                self._get(**{name: "locl"})
            self.assertIn(f"Invalid {name}='locl'", str(raised.exception))


class TestCallRelayportApi(unittest.TestCase):
    def _called_url(self, cli_env: str) -> str:
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        with unittest.mock.patch.dict(
            os.environ,
            {"API_TOKEN": "test-token", "SITE_DOMAIN": "trade.example.com"},
            clear=True,
        ), unittest.mock.patch("urllib.request.urlopen", return_value=response) as urlopen:
            call_relayport_api("/relays/ibkr/poll/1", cli_env=cli_env)
        request = urlopen.call_args.args[0]
        return str(request.full_url)

    def test_local_calls_the_local_stack(self) -> None:
        self.assertEqual(
            self._called_url("local"), "http://localhost:15001/relays/ibkr/poll/1",
        )

    def test_prod_calls_the_site_domain(self) -> None:
        self.assertEqual(
            self._called_url("prod"), "https://trade.example.com/relays/ibkr/poll/1",
        )

    def test_unknown_env_exits_before_any_request(self) -> None:
        with unittest.mock.patch("urllib.request.urlopen") as urlopen, \
             self.assertRaises(SystemExit):
            call_relayport_api("/health", cli_env="locl")
        urlopen.assert_not_called()
