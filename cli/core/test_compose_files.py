"""Every command that starts services on the droplet names its compose files.

Compose takes them from a ``COMPOSE_FILE`` line of ``.env`` otherwise, so a
wrong env file could start the services with ``docker-compose.local.yml``.
"""

import contextlib
import io
import os
import re
import subprocess
import unittest.mock
import urllib.error

from cli.core import compose_invocation, config
from cli.core.test_secret_files import StartServicesTestCase

_BASE = "-f docker-compose.yml"
_SHARED = f"{_BASE} -f docker-compose.shared.yml -f docker-compose.shared-network.yml"
_SHARED_NETWORK = f"{_BASE} -f docker-compose.shared-network.yml"
_REMOTE_OVERLAY = "/opt/test-project/docker-compose.shared-network.yml"


class TestStartCommandsNameTheComposeFiles(StartServicesTestCase):
    def assert_started_with(self, compose_files: str) -> None:
        (start,) = [step for step in self.steps if " up -d" in step]
        self.assertRegex(start, rf" docker compose {re.escape(compose_files)} up -d")

    def use_standalone_mode(self, shared_network: str = "") -> None:
        # Undone by the patch of the whole environment in setUp.
        os.environ.update({"DEPLOY_MODE": "standalone", "SHARED_NETWORK": shared_network})

    def test_sync(self) -> None:
        self.use_standalone_mode()
        self.run_sync(services=[])
        self.assert_started_with(_BASE)

    def test_sync_of_one_service(self) -> None:
        self.use_standalone_mode()
        self.run_sync(services=["web"])
        self.assert_started_with(_BASE)

    def test_sync_with_a_shared_network(self) -> None:
        self.use_standalone_mode(shared_network="test-net")
        self.run_sync(services=[])
        self.assert_started_with(_SHARED_NETWORK)

    def test_sync_in_shared_mode(self) -> None:
        self.run_sync(services=[])
        self.assert_started_with(_SHARED)

    def test_standalone_deploy(self) -> None:
        self.use_standalone_mode()
        self.run_standalone_deploy()
        self.assert_started_with(_BASE)

    def test_shared_deploy(self) -> None:
        self.run_shared_deploy()
        self.assert_started_with(_SHARED)

    def test_resume(self) -> None:
        self.use_standalone_mode()
        self.run_resume()
        self.assert_started_with(_BASE)
        self.assertNotIn(_REMOTE_OVERLAY, self.copies)

    def test_resume_with_a_shared_network(self) -> None:
        self.use_standalone_mode(shared_network="test-net")
        self.record_remote_steps("cli.core")  # where ensure_shared_network calls ssh
        self.run_resume()
        self.assert_started_with(_SHARED_NETWORK)
        for step in (f"scp {_REMOTE_OVERLAY}", "docker network create test-net"):
            self.assertLess(self.step_index(step), self.step_index(" up -d"))
        self.assertEqual(
            self.copies[_REMOTE_OVERLAY],
            self.project_dir / "docker-compose.shared-network.yml",
        )
        self.assertEqual(self.strict_steps, [])

    def test_resume_that_fails_once_the_droplet_exists_says_not_to_run_it_again(self) -> None:
        self.use_standalone_mode(shared_network="test-net")
        self.record_remote_steps("cli.core")  # where ensure_shared_network calls ssh
        for step in (f"scp {_REMOTE_OVERLAY}", "mv -f", "docker network create", " up -d"):
            with self.subTest(step=step):
                self.failing_step = step
                with contextlib.redirect_stderr(io.StringIO()) as stderr, \
                     self.assertRaises(subprocess.CalledProcessError):
                    self.run_resume()
                self.assertIn("Do not run resume a second time", stderr.getvalue())
                # Only the output of the start command is captured, so only it is printed.
                self.assertEqual("reason of the failure" in stderr.getvalue(), step == " up -d")
                self.assertNotIn(("DELETE", "/snapshots/1"), self.api_calls)
                self.assertTrue((self.project_dir / ".pause-state").exists())

    def assert_resume_warns_against_a_second_run(self, error: type[BaseException]) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(error):
            self.run_resume()
        self.assertIn("Do not run resume a second time", stderr.getvalue())
        self.assertTrue((self.project_dir / ".pause-state").exists())

    def test_resume_warns_when_the_droplet_does_not_start_in_time(self) -> None:
        self.droplet_status = "new"
        self.assert_resume_warns_against_a_second_run(SystemExit)

    def test_resume_warns_when_env_cannot_be_pushed(self) -> None:
        self.failing_step = "scp /opt/test-project/.env"
        self.assert_resume_warns_against_a_second_run(SystemExit)
        self.assertNotIn(("DELETE", "/snapshots/1"), self.api_calls)

    def test_resume_warns_when_digitalocean_fails_once_the_droplet_exists(self) -> None:
        for call, error in (
            (("GET", "/droplets/1"), KeyboardInterrupt()),  # Ctrl-C during the wait
            (("GET", "/droplets/1"), urllib.error.URLError("no network")),
            (("POST", "/reserved_ips/1.2.3.4/actions"), SystemExit(1)),
            (("DELETE", "/snapshots/1"), SystemExit(1)),
        ):
            with self.subTest(call=call, error=error):
                self.api_errors = {call: error}
                self.assert_resume_warns_against_a_second_run(type(error))

    def test_resume_can_be_run_again_when_no_droplet_was_created(self) -> None:
        self.api_errors = {("POST", "/droplets"): SystemExit(1)}
        with contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            self.run_resume()
        self.assertNotIn("Do not run resume", stderr.getvalue())

    def test_resume_passes_the_same_variables_as_deploy(self) -> None:
        self.use_standalone_mode(shared_network="test-net")
        config().compose_env_fn = lambda: {"EXTRA": "1"}
        config().compose_profiles_fn = lambda: "web"
        self.run_standalone_deploy()
        deploy_start = self.steps[self.step_index(" up -d")]
        self.steps.clear()
        self.run_resume()
        resume_start = self.steps[self.step_index(" up -d")]
        for variable in ("EXTRA='1'", "SHARED_NETWORK='test-net'", "COMPOSE_PROFILES='web'"):
            self.assertIn(variable, deploy_start)
        self.assertEqual(
            resume_start.split(" up -d")[0], deploy_start.split(" up -d")[0],
        )

    def test_resume_checks_the_network_name_before_it_creates_a_droplet(self) -> None:
        self.use_standalone_mode(shared_network="not valid")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_resume()
        self.assertEqual(self.api_calls, [])

    def test_resume_in_shared_mode_needs_a_network_before_it_creates_a_droplet(self) -> None:
        os.environ["SHARED_NETWORK"] = ""  # Undone by the patch of the environment in setUp.
        with contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            self.run_resume()
        self.assertIn("SHARED_NETWORK must be set", stderr.getvalue())
        self.assertEqual(self.api_calls, [])

    def test_commands_that_look_at_the_services_name_the_same_files(self) -> None:
        for mode, network, compose_files in (
            ("standalone", "", _BASE),
            ("standalone", "test-net", _SHARED_NETWORK),
            ("shared", "test-net", _SHARED),
        ):
            with self.subTest(mode=mode, network=network), unittest.mock.patch.dict(
                "os.environ", {"DEPLOY_MODE": mode, "SHARED_NETWORK": network},
            ):
                self.assertEqual(compose_invocation()[1].strip(), compose_files)
