"""Tests that every container image is named by its full version and its digest.

A tag such as ``3.11-slim`` moves, and a machine keeps the image it once
pulled under it: only a digest says which image runs. Dependabot proposes the
new versions, for the directories that ``.github/dependabot.yml`` lists.
"""

import re
import unittest
from pathlib import Path

from cli import PROJECT_DIR

_DEPENDABOT_FILE = PROJECT_DIR / ".github" / "dependabot.yml"
_COMPOSE_IMAGE = re.compile(r"^\s+image:\s*(\S+)", re.MULTILINE)
_DOCKERFILE_FROM = re.compile(
    r"^FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", re.MULTILINE | re.IGNORECASE,
)
# A name, a tag that starts with a full version, and the digest of the image.
_VERSION_AND_DIGEST = re.compile(
    r"(?P<name>[a-z0-9][a-z0-9._/-]*):\d+\.\d+\.\d+[A-Za-z0-9._-]*@sha256:[0-9a-f]{64}"
)
_DEPENDABOT_ECOSYSTEM = re.compile(r'\s*- package-ecosystem: "([a-z-]+)"')
_DEPENDABOT_DIRECTORY = re.compile(r'\s*(?:directory:|-) "(/[^"]*)"')


def _find_compose_files() -> list[Path]:
    return sorted(PROJECT_DIR.glob("docker-compose*.yml"))


def _find_dockerfiles() -> list[Path]:
    return sorted(PROJECT_DIR.glob("services/*/Dockerfile*"))


def _find_dockerfile_images(dockerfile: str) -> list[str]:
    """Return the images a Dockerfile starts from, without its own earlier stages."""
    images: list[str] = []
    stages: set[str] = set()
    for image, stage in _DOCKERFILE_FROM.findall(dockerfile):
        if image not in stages:
            images.append(image)
        if stage:
            stages.add(stage)
    return images


def _find_images_by_file() -> dict[str, list[str]]:
    """Return the images each compose file and each Dockerfile names, by the file's path."""
    images = {
        str(path.relative_to(PROJECT_DIR)): _COMPOSE_IMAGE.findall(path.read_text())
        for path in _find_compose_files()
    }
    for path in _find_dockerfiles():
        images[str(path.relative_to(PROJECT_DIR))] = _find_dockerfile_images(path.read_text())
    return images


def _read_dependabot_entries(dependabot_file: str) -> list[tuple[str, set[str]]]:
    """Return the package ecosystem and the directories of each entry of the file."""
    entries: list[tuple[str, set[str]]] = []
    for line in dependabot_file.splitlines():
        ecosystem = _DEPENDABOT_ECOSYSTEM.fullmatch(line)
        directory = _DEPENDABOT_DIRECTORY.fullmatch(line)
        if ecosystem:
            entries.append((ecosystem.group(1), set()))
        elif directory and entries:
            entries[-1][1].add(directory.group(1))
    return entries


class TestFindDockerfileImages(unittest.TestCase):
    def test_leaves_out_a_stage_of_the_same_file(self) -> None:
        dockerfile = (
            "ARG VERSION=1\n"
            "# FROM commented:1.0.0\n"
            "FROM builder:1.2.3 AS packages\n"
            "RUN echo FROM nothing\n"
            "FROM --platform=linux/amd64 tools:4.5.6 as tools\n"
            "FROM packages AS more\n"
            "FROM runtime:7.8.9\n"
            "COPY --from=packages /a /a\n"
        )
        self.assertEqual(
            _find_dockerfile_images(dockerfile), ["builder:1.2.3", "tools:4.5.6", "runtime:7.8.9"],
        )


class TestReadDependabotEntries(unittest.TestCase):
    def test_reads_one_directory_and_a_list_of_them(self) -> None:
        dependabot_file = (
            "version: 2\nupdates:\n"
            '  - package-ecosystem: "docker"\n    directory: "/services/one"\n'
            '    labels:\n      - "dependencies"\n'
            '  - package-ecosystem: "docker"\n    directories:\n'
            '      - "/services/two"\n      - "/services/three"\n'
            '  - package-ecosystem: "pip"\n    directory: "/"\n'
        )
        self.assertEqual(
            _read_dependabot_entries(dependabot_file),
            [
                ("docker", {"/services/one"}),
                ("docker", {"/services/two", "/services/three"}),
                ("pip", {"/"}),
            ],
        )


class TestContainerImages(unittest.TestCase):
    def setUp(self) -> None:
        self.images_by_file = _find_images_by_file()

    def test_finds_the_images_of_the_project(self) -> None:
        self.assertEqual(len(self.images_by_file["docker-compose.yml"]), 1)
        self.assertEqual(len(self.images_by_file["services/relay_core/Dockerfile"]), 2)
        for file in (
            "services/console_ui/Dockerfile",
            "services/debug/Dockerfile",
            "services/market_data/Dockerfile",
            "services/user_code_sandbox/Dockerfile",
        ):
            with self.subTest(file=file):
                self.assertTrue(self.images_by_file[file])

    def test_every_image_names_its_full_version_and_its_digest(self) -> None:
        for file, images in self.images_by_file.items():
            for image in images:
                with self.subTest(file=file, image=image):
                    self.assertRegex(image, f"^(?:{_VERSION_AND_DIGEST.pattern})$")

    def test_every_python_image_is_the_same(self) -> None:
        """The services share code and pinned dependencies: one Python for all of them."""
        python_images = {
            file: set(images_of_name)
            for file, images in self.images_by_file.items()
            if (images_of_name := [image for image in images if image.startswith("python:")])
        }
        self.assertEqual(
            sorted(python_images),
            [
                "services/debug/Dockerfile",
                "services/market_data/Dockerfile",
                "services/relay_core/Dockerfile",
            ],
        )
        self.assertEqual(len(set().union(*python_images.values())), 1, python_images)


class TestDependabotProposesNewImages(unittest.TestCase):
    """A pinned image that Dependabot does not read stays as it is for ever."""

    def setUp(self) -> None:
        self.entries = _read_dependabot_entries(_DEPENDABOT_FILE.read_text())

    def test_reads_the_compose_files(self) -> None:
        self.assertIn(("docker-compose", {"/"}), self.entries)

    def test_reads_every_directory_that_holds_a_dockerfile(self) -> None:
        listed = set().union(*(
            directories for ecosystem, directories in self.entries if ecosystem == "docker"
        ))
        for path in _find_dockerfiles():
            directory = "/" + str(path.parent.relative_to(PROJECT_DIR))
            with self.subTest(directory=directory):
                self.assertIn(directory, listed)

    def test_python_images_are_one_entry(self) -> None:
        """One entry is one pull request: an update of one directory alone fails the tests."""
        python_directories = {
            "/" + str(path.parent.relative_to(PROJECT_DIR))
            for path in _find_dockerfiles()
            if any(image.startswith("python:") for image in _find_dockerfile_images(path.read_text()))
        }
        self.assertIn(("docker", python_directories), self.entries)
