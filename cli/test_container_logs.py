"""Tests that every container's log has a size limit in the compose files.

Docker's default log driver keeps every line a container writes. A request
from anyone writes one, so without a limit the logs fill the disk, which also
holds the databases.
"""

import re
import unittest

from cli import PROJECT_DIR

_BASE_COMPOSE_FILE = "docker-compose.yml"
# The service whose log holds request bodies: it keeps much less, on purpose.
_SERVICE_WITH_ITS_OWN_LIMITS = "debug"
_SHARED_LIMITS_LINE = "    logging: *log-limits"
_SHARED_LIMITS = re.compile(
    r"^x-log-limits: &log-limits\n"
    r"  driver: json-file\n"
    r"  options:\n"
    r'    max-size: "[1-9][0-9]*[kmg]"\n'
    r'    max-file: "[1-9][0-9]*"\n',
    re.MULTILINE,
)
_OWN_LIMITS = re.compile(
    r"^    logging:\n"
    r"(?:      #.*\n)*"
    r"      driver: json-file\n"
    r"      options:\n"
    r'        max-size: "[1-9][0-9]*[kmg]"\n'
    r'        max-file: "[1-9][0-9]*"\n',
    re.MULTILINE,
)
_SERVICE_NAME = re.compile(r"  ([a-z][a-z0-9_-]*):")


def _read_services(compose_file: str) -> dict[str, str]:
    """Return the text of each service of a compose file, by the service's name."""
    services: dict[str, str] = {}
    name: str | None = None
    in_services = False
    for line in compose_file.splitlines():
        if line and not line.startswith((" ", "#")):
            in_services = line.split("#")[0].rstrip() == "services:"
            name = None
        elif in_services:
            started = _SERVICE_NAME.fullmatch(line.split(" #")[0].rstrip())
            if started:
                name = started.group(1)
                services[name] = ""
            elif name is not None:
                services[name] += line + "\n"
    return services


class TestReadServices(unittest.TestCase):
    def test_returns_the_lines_of_each_service(self) -> None:
        compose_file = (
            "x-limits: &limits\n  driver: json-file\n"
            "services:\n"
            "  first:\n    image: one\n\n    # A comment.\n    logging: *limits\n"
            "  second_service: # Its comment.\n    image: two\n"
            "volumes:\n  data:\n    driver: local\n"
        )
        self.assertEqual(
            _read_services(compose_file),
            {
                "first": "    image: one\n\n    # A comment.\n    logging: *limits\n",
                "second_service": "    image: two\n",
            },
        )


class TestContainerLogLimits(unittest.TestCase):
    def test_shared_limits_name_the_driver_a_size_and_a_number_of_files(self) -> None:
        """``max-size`` alone keeps one file; the options belong to ``json-file``."""
        compose_file = (PROJECT_DIR / _BASE_COMPOSE_FILE).read_text()
        self.assertEqual(len(_SHARED_LIMITS.findall(compose_file)), 1)

    def test_every_service_limits_its_log(self) -> None:
        services = _read_services((PROJECT_DIR / _BASE_COMPOSE_FILE).read_text())
        self.assertIn("relays", services)
        self.assertIn(_SERVICE_WITH_ITS_OWN_LIMITS, services)
        for name, text in services.items():
            with self.subTest(service=name):
                if name == _SERVICE_WITH_ITS_OWN_LIMITS:
                    self.assertEqual(len(_OWN_LIMITS.findall(text)), 1)
                else:
                    self.assertEqual(text.splitlines().count(_SHARED_LIMITS_LINE), 1)

    def test_no_other_compose_file_changes_the_log_of_a_service(self) -> None:
        """A file applied on top of the base one must not take a limit away."""
        other_files = sorted(
            path for path in PROJECT_DIR.glob("docker-compose*.yml")
            if path.name != _BASE_COMPOSE_FILE
        )
        self.assertIn(PROJECT_DIR / "docker-compose.test.yml", other_files)
        for path in other_files:
            for name, text in _read_services(path.read_text()).items():
                with self.subTest(file=path.name, service=name):
                    self.assertNotRegex(text, r"(?m)^ +logging:")
