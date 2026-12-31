"""Tests for the pre-deploy checks and the file transfer of a file-syncing deploy."""

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
import unittest.mock
from collections.abc import Callable
from pathlib import Path

from cli.core import CoreConfig
from cli.core.sync import _artifact_dirs, _run_checks, _sync_local_files


def _config(
    project_dir: Path,
    artifact_dirs: list[str],
    build_artifacts_fn: Callable[[], None] | None = None,
) -> CoreConfig:
    return CoreConfig(
        project_name="test-project",
        project_dir=project_dir,
        terraform_vars={},
        required_env=[],
        service_map={},
        artifact_dirs=artifact_dirs,
        build_artifacts_fn=build_artifacts_fn,
    )


class TestArtifactDirs(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project_dir = root / "project"
        (self.project_dir / "services" / "web" / "dist").mkdir(parents=True)
        # A real directory next to the project, so an entry pointing there is
        # rejected for being outside the project, not for being missing.
        self.outside_dir = root / "outside"
        self.outside_dir.mkdir()

    def _stops_the_deploy(self, artifact_dirs: list[str]) -> str:
        """Run the check, expect it to exit, and return the error it printed."""
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            _artifact_dirs(_config(self.project_dir, artifact_dirs))
        return stderr.getvalue()

    def test_returns_each_dir_as_a_clean_relative_path(self) -> None:
        (self.project_dir / "build").mkdir()
        entries = ["services/web/dist/", "./build", "services/web/../web/dist"]
        self.assertEqual(
            _artifact_dirs(_config(self.project_dir, entries)),
            ["services/web/dist", "build", "services/web/dist"],
        )

    def test_no_entries_ship_nothing(self) -> None:
        self.assertEqual(_artifact_dirs(_config(self.project_dir, [])), [])

    def test_missing_dir_stops_the_deploy(self) -> None:
        error = self._stops_the_deploy(["services/web/build"])
        self.assertIn("'services/web/build' not found", error)

    def test_checks_every_entry_not_only_the_first(self) -> None:
        error = self._stops_the_deploy(["services/web/dist", "services/api/dist"])
        self.assertIn("'services/api/dist' not found", error)

    def test_dir_outside_the_project_stops_the_deploy(self) -> None:
        (self.project_dir / "linked-out").symlink_to(self.outside_dir, target_is_directory=True)
        for entry in ("../outside", str(self.outside_dir), "linked-out"):
            with self.subTest(entry=entry):
                error = self._stops_the_deploy([entry])
                self.assertIn("is not a directory inside the project", error)

    def test_project_root_stops_the_deploy(self) -> None:
        for entry in (".", "", "services/.."):
            with self.subTest(entry=entry):
                error = self._stops_the_deploy([entry])
                self.assertIn("is not a directory inside the project", error)


class TestRunChecks(unittest.TestCase):
    """``_run_checks`` with every command faked; ``steps`` records what ran, in order."""

    def setUp(self) -> None:
        self.steps: list[str] = []
        self.failing_step = ""
        self.rewriting_step = ""
        self.dirty_from_the_start = False

    def _fake_run(self, cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        step = " ".join(cmd)
        if step == "git rev-parse --abbrev-ref HEAD":
            return subprocess.CompletedProcess(cmd, 0, stdout="main\n")
        if step == "git status --porcelain":
            dirty = self.dirty_from_the_start or self.rewriting_step in self.steps
            return subprocess.CompletedProcess(cmd, 0, stdout=" M README.md\n" if dirty else "")
        self.steps.append(step)
        if step == self.failing_step:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    def _run(self, *, skip_e2e: bool) -> None:
        cfg = _config(Path("/project"), [], lambda: self.steps.append("build"))
        with unittest.mock.patch("cli.core._config", cfg), \
             unittest.mock.patch("subprocess.run", side_effect=self._fake_run), \
             contextlib.redirect_stdout(io.StringIO()):
            _run_checks(skip_e2e)

    def test_builds_after_every_other_check(self) -> None:
        self._run(skip_e2e=False)
        self.assertEqual(
            self.steps, ["make typecheck", "make lint", "make test", "make e2e", "build"],
        )

    def test_builds_when_e2e_is_skipped(self) -> None:
        self._run(skip_e2e=True)
        self.assertEqual(self.steps, ["make typecheck", "make lint", "make test", "build"])

    def test_failed_check_stops_before_the_build(self) -> None:
        for failing_step in ("make typecheck", "make lint", "make test", "make e2e"):
            with self.subTest(failing_step=failing_step):
                self.steps.clear()
                self.failing_step = failing_step
                with self.assertRaises(subprocess.CalledProcessError):
                    self._run(skip_e2e=False)
                self.assertEqual(self.steps[-1], failing_step)

    def test_uncommitted_changes_stop_the_deploy_before_any_check(self) -> None:
        self.dirty_from_the_start = True
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self._run(skip_e2e=False)
        self.assertIn("uncommitted changes", stderr.getvalue())
        self.assertEqual(self.steps, [])

    def test_files_rewritten_by_lint_stop_the_deploy(self) -> None:
        self.rewriting_step = "make lint"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self._run(skip_e2e=False)
        self.assertIn(" M README.md", stderr.getvalue())
        self.assertEqual(self.steps, ["make typecheck", "make lint"])


class TestSyncLocalFiles(unittest.TestCase):
    """``_sync_local_files`` with every command faked, so nothing leaves the machine."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project_dir = Path(tmp.name)
        (self.project_dir / "services" / "web" / "dist").mkdir(parents=True)
        self.commands: list[list[str]] = []

    def _fake_run(self, cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="abc123\n")

    def _sync(self, artifact_dirs: list[str]) -> None:
        cfg = _config(self.project_dir, artifact_dirs)
        with unittest.mock.patch("cli.core._config", cfg), \
             unittest.mock.patch.dict(os.environ, {"SSH_KEY": "/keys/test"}), \
             unittest.mock.patch("shutil.which", return_value="/usr/bin/rsync"), \
             unittest.mock.patch("subprocess.run", side_effect=self._fake_run), \
             contextlib.redirect_stdout(io.StringIO()):
            _sync_local_files("1.2.3.4")

    def test_sends_the_project_then_the_artifact_dir(self) -> None:
        self._sync(["services/web/dist"])

        main_rsync, mkdir, artifact_rsync, git_sha, write_sha = self.commands
        self.assertEqual(main_rsync[0], "rsync")
        self.assertEqual(
            main_rsync[-2:], [f"{self.project_dir}/", "root@1.2.3.4:/opt/test-project/"],
        )
        self.assertEqual(
            mkdir,
            ["ssh", "-i", "/keys/test", "root@1.2.3.4",
             "mkdir -p /opt/test-project/services/web/dist"],
        )
        # Compared whole: it deletes on the droplet, and must not follow
        # .gitignore, which would skip the build output it is there to send.
        self.assertEqual(
            artifact_rsync,
            ["rsync", "-az", "--delete",
             "-e", "ssh -i /keys/test -o StrictHostKeyChecking=yes",
             f"{self.project_dir}/services/web/dist/",
             "root@1.2.3.4:/opt/test-project/services/web/dist/"],
        )
        self.assertEqual(git_sha, ["git", "rev-parse", "HEAD"])
        self.assertIn(".deployed-sha", write_sha[-1])

    def test_missing_artifact_dir_exits_with_no_command_run(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self._sync(["services/web/dist", "services/api/dist"])
        self.assertIn("'services/api/dist' not found", stderr.getvalue())
        self.assertEqual(self.commands, [])
