"""Tests for the secret files of ``CoreConfig``: when they are checked, compared
with the droplet's and pushed, by every command that starts services there."""

import argparse
import contextlib
import io
import itertools
import subprocess
import tempfile
import unittest
import unittest.mock
from collections.abc import Callable
from pathlib import Path

from cli.core import CoreConfig, config, deploy, resume, set_config, sync
from cli.core.secret_files import (
    check_droplet_secret_files,
    find_secret_files,
    push_secret_files,
)

_IP = "1.2.3.4"


class SecretFilesTestCase(unittest.TestCase):
    """Runs with a throwaway config, and records every remote step in ``steps``."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project_dir = Path(tmp.name)
        # Whatever config the project set comes back after the test.
        saved_config = unittest.mock.patch("cli.core._config", None)
        saved_config.start()
        self.addCleanup(saved_config.stop)
        self.steps: list[str] = []
        # The steps that check the host key strictly: a restored droplet can have a new one.
        self.strict_steps: list[str] = []
        # The local file of each copy, by remote path.
        self.copies: dict[str, object] = {}
        # A remote step that contains this text fails.
        self.failing_step: str | None = None
        # What run_resume's stand-in for DigitalOcean raises, by method and path.
        self.api_errors: dict[tuple[str, str], BaseException] = {}
        self.droplet_status = "active"
        self.use_config(files=["first", "second"])

    def use_config(
        self,
        files: list[str],
        check: Callable[[str, bool], None] | None = None,
    ) -> None:
        def record_check(ip: str, strict_host_check: bool) -> None:
            self.steps.append("check droplet")

        set_config(CoreConfig(
            project_name="test-project",
            project_dir=self.project_dir,
            terraform_vars={},
            required_env=[],
            service_map={"web": "web"},
            secret_dir=".secrets",
            secret_files_fn=lambda: files,
            check_droplet_secret_files_fn=check or record_check,
        ))

    def record_remote_steps(self, module: str) -> None:
        """Replace ssh and scp in *module* with recorders."""
        def record(step: str, strict_host_check: bool, capture: bool = False) -> None:
            self.steps.append(step)
            if strict_host_check:
                self.strict_steps.append(step)
            if self.failing_step and self.failing_step in step:
                raise subprocess.CalledProcessError(
                    1, step, stderr="reason of the failure" if capture else None,
                )

        def ssh(
            ip: str, command: str, strict_host_check: bool = True, capture: bool = False,
        ) -> subprocess.CompletedProcess[str]:
            record(f"ssh {command}", strict_host_check, capture)
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")

        def scp(local: object, remote: str, ip: str, strict_host_check: bool = True) -> None:
            self.copies[remote] = local
            record(f"scp {remote}", strict_host_check)

        for name, recorder in (("ssh_cmd", ssh), ("scp_file", scp)):
            patcher = unittest.mock.patch(f"{module}.{name}", side_effect=recorder)
            patcher.start()
            self.addCleanup(patcher.stop)

    def step_index(self, text: str) -> int:
        """Return the position of the first step that contains *text*."""
        for index, step in enumerate(self.steps):
            if text in step:
                return index
        self.fail(f"No step contains {text!r}: {self.steps}")


class TestPushSecretFiles(SecretFilesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.record_remote_steps("cli.core.secret_files")

    def test_each_file_is_renamed_into_place_once_it_is_complete_and_private(self) -> None:
        push_secret_files(_IP)
        directory = "/opt/test-project/.secrets"
        self.assertEqual(self.steps, [
            f"ssh mkdir -p {directory} && chmod 700 {directory}",
            f"scp {directory}/.first.incoming",
            f"ssh chmod 600 {directory}/.first.incoming && "
            f"mv -f {directory}/.first.incoming {directory}/first",
            f"scp {directory}/.second.incoming",
            f"ssh chmod 600 {directory}/.second.incoming && "
            f"mv -f {directory}/.second.incoming {directory}/second",
        ])

    def test_nothing_is_sent_when_no_file_is_needed(self) -> None:
        self.use_config(files=[])
        self.assertEqual(find_secret_files(), [])
        check_droplet_secret_files(_IP)
        push_secret_files(_IP)
        self.assertEqual(self.steps, [])

    def test_droplet_that_cannot_be_asked_stops_the_command(self) -> None:
        def fail(ip: str, strict_host_check: bool) -> None:
            raise subprocess.CalledProcessError(255, ["ssh"])

        self.use_config(files=["first"], check=fail)
        with contextlib.redirect_stderr(io.StringIO()) as stderr, \
             self.assertRaises(SystemExit):
            check_droplet_secret_files(_IP)
        self.assertIn("Could not read which secret files", stderr.getvalue())


class StartServicesTestCase(SecretFilesTestCase):
    """Runs each command that starts services on the droplet, with nothing leaving the machine."""

    def setUp(self) -> None:
        super().setUp()
        self.record_remote_steps("cli.core.secret_files")
        (self.project_dir / ".env").write_text("")
        env = {"DROPLET_IP": _IP, "DEPLOY_MODE": "shared", "SHARED_NETWORK": "test-net"}
        for patcher in (
            unittest.mock.patch.dict("os.environ", env, clear=True),
            unittest.mock.patch("cli.core.ssh_cmd"),
            unittest.mock.patch("cli.core.sanity_check.post_deploy_sanity_check"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)

    def run_sync(self, services: list[str]) -> None:
        self.record_remote_steps("cli.core.sync")
        sync.run(argparse.Namespace(
            services=services, local_files=False, build=False, skip_e2e=False,
            skip_post_check=True,
        ))

    def _record_checks_and_rsync(self) -> None:
        for name, step in (("_run_checks", "run checks"), ("_sync_local_files", "rsync")):
            patcher = unittest.mock.patch(
                f"cli.core.sync.{name}",
                side_effect=lambda *_, step=step, **__: self.steps.append(step),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_shared_deploy(self) -> None:
        self.record_remote_steps("cli.core.deploy")
        self._record_checks_and_rsync()
        deploy.run(argparse.Namespace(skip_post_check=True))

    def run_standalone_deploy(self) -> None:
        self.record_remote_steps("cli.core.deploy")
        self._record_checks_and_rsync()

        def terraform(*args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
            self.steps.append(f"terraform {args[0]}")
            return subprocess.CompletedProcess([], 0, stdout=_IP, stderr="")

        with unittest.mock.patch.dict("os.environ", {
            "DEPLOY_MODE": "standalone", "SSH_KEY": str(self.project_dir / "ssh" / "key"),
        }), unittest.mock.patch("cli.core.deploy.terraform", side_effect=terraform), \
             unittest.mock.patch("cli.core.deploy.shutil.which", return_value="/bin/true"):
            deploy.run(argparse.Namespace(skip_post_check=True))

    def run_resume(self) -> None:
        """Run resume against a stand-in for DigitalOcean's API; its calls go to ``api_calls``."""
        self.record_remote_steps("cli.core.resume")
        (self.project_dir / ".pause-state").write_text(
            f"SNAPSHOT_ID=1\nSNAPSHOT_NAME=snap\nRESERVED_IP={_IP}\nDROPLET_REGION=xyz\n"
        )

        def answer(method: str, path: str, data: object = None) -> dict[str, object]:
            if (method, path) in self.api_errors:
                raise self.api_errors[method, path]
            return {"ssh_keys": [], "droplet": {"id": 1, "status": self.droplet_status}}

        with unittest.mock.patch("cli.core.resume.time.sleep"), \
             unittest.mock.patch("cli.core.resume.do_api", side_effect=answer) as do_api:
            try:
                resume.run(argparse.Namespace())
            finally:
                self.api_calls = [call.args[:2] for call in do_api.call_args_list]


class TestCommandsPushSecretFiles(StartServicesTestCase):
    """The droplet's files are compared before the first transfer, and the new
    ones are in place before the services start."""

    def assert_checked_then_pushed_then_started(self, start: str = "up -d") -> None:
        first_transfer = min(
            index for index, step in enumerate(self.steps)
            if step.startswith("scp") or step == "rsync"
        )
        self.assertLess(self.step_index("check droplet"), first_transfer)
        self.assertLess(self.step_index("mv -f"), self.step_index(start))
        self.assertIn("/second", self.steps[self.step_index(start) - 1])

    def test_sync(self) -> None:
        self.run_sync(services=[])
        self.assert_checked_then_pushed_then_started()

    def test_shared_deploy(self) -> None:
        self.run_shared_deploy()
        self.assert_checked_then_pushed_then_started()

    def test_standalone_deploy(self) -> None:
        self.run_standalone_deploy()
        self.assert_checked_then_pushed_then_started()
        self.assertLess(self.step_index("terraform apply"), self.step_index("check droplet"))

    def test_standalone_deploy_checks_the_local_files_before_anything_is_provisioned(self) -> None:
        cfg = config()
        cfg.secret_files_fn = unittest.mock.Mock(side_effect=SystemExit)
        with unittest.mock.patch.dict("os.environ", {"DEPLOY_MODE": "standalone"}), \
             unittest.mock.patch("cli.core.deploy.terraform") as terraform, \
             unittest.mock.patch("cli.core.deploy.shutil.which", return_value="/bin/true"), \
             self.assertRaises(SystemExit):
            deploy.run(argparse.Namespace(skip_post_check=True))
        terraform.assert_not_called()

    def test_resume(self) -> None:
        self.run_resume()
        self.assertLess(self.step_index("check droplet"), self.step_index("mv -f"))
        self.assertLess(self.step_index("mv -f"), self.step_index("up -d"))

    def test_resume_keeps_the_snapshot_when_the_droplet_has_another_file(self) -> None:
        self.use_config(files=["first"], check=unittest.mock.Mock(side_effect=SystemExit))
        with contextlib.redirect_stderr(io.StringIO()) as stderr, \
             self.assertRaises(SystemExit):
            self.run_resume()
        self.assertIn("Do not run resume a second time", stderr.getvalue())
        self.assertNotIn(("DELETE", "/snapshots/1"), self.api_calls)
        self.assertTrue((self.project_dir / ".pause-state").exists())
        self.assertFalse([step for step in self.steps if "mv -f" in step or "up -d" in step])


class TestRsyncLeavesTheSecretDirAlone(SecretFilesTestCase):
    def test_secret_dir_is_excluded(self) -> None:
        with unittest.mock.patch("cli.core.sync.subprocess.run") as run, \
             unittest.mock.patch("cli.core.sync.ssh_cmd"), \
             unittest.mock.patch("cli.core.sync.shutil.which", return_value="/usr/bin/rsync"), \
             contextlib.redirect_stdout(io.StringIO()):
            sync._sync_local_files(_IP)
        command = run.call_args_list[0].args[0]
        self.assertIn(("--exclude", "/.secrets/"), list(itertools.pairwise(command)))


class TestDeployRunsThePreSyncHook(SecretFilesTestCase):
    def test_problem_found_by_the_hook_stops_the_deploy(self) -> None:
        (self.project_dir / ".env").write_text("")
        config().pre_sync_hook = unittest.mock.Mock(side_effect=SystemExit)
        for mode in ("shared", "standalone"):
            with self.subTest(mode=mode), \
                 unittest.mock.patch.dict("os.environ", {"DEPLOY_MODE": mode}, clear=True), \
                 unittest.mock.patch(f"cli.core.deploy._deploy_{mode}") as deploy_mode, \
                 self.assertRaises(SystemExit):
                deploy.run(argparse.Namespace(skip_post_check=True))
            deploy_mode.assert_not_called()

    def test_warnings_are_printed_after_a_deploy_that_fails(self) -> None:
        (self.project_dir / ".env").write_text("")
        config().pre_sync_hook = lambda: ["check this"]
        with unittest.mock.patch.dict("os.environ", {"DEPLOY_MODE": "shared"}, clear=True), \
             unittest.mock.patch("cli.core.deploy._deploy_shared", side_effect=SystemExit), \
             contextlib.redirect_stderr(io.StringIO()) as stderr, \
             self.assertRaises(SystemExit):
            deploy.run(argparse.Namespace(skip_post_check=True))
        self.assertIn("WARNING: check this", stderr.getvalue())
