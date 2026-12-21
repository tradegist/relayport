"""Tests for the check on ``CoreConfig.artifact_dirs`` before a file-syncing deploy."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from cli.core import CoreConfig
from cli.core.sync import _artifact_dirs


def _config(project_dir: Path, artifact_dirs: list[str]) -> CoreConfig:
    return CoreConfig(
        project_name="test-project",
        project_dir=project_dir,
        terraform_vars={},
        required_env=[],
        service_map={},
        artifact_dirs=artifact_dirs,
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
