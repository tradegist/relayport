"""Tests for the web console bundle build in cli/__init__.py.

The CLI's own environment holds every secret from .env once ``load_env()``
has run, and Vite embeds any ``VITE_*`` variable in the public bundle, so the
build must only ever see the variables npm and Node need.
"""

import os
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from cli import CONSOLE_BUNDLE_DIR, _build_console_bundle, _build_env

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
