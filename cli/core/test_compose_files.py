"""Every command that starts services on the droplet names its compose files.

Compose takes them from a ``COMPOSE_FILE`` line of ``.env`` otherwise, so a
wrong env file could start the services with ``docker-compose.local.yml``.
"""

import os
import re
import unittest.mock

from cli.core import compose_invocation
from cli.core.test_secret_files import StartServicesTestCase

_BASE = "-f docker-compose.yml"
_SHARED = f"{_BASE} -f docker-compose.shared.yml -f docker-compose.shared-network.yml"
_SHARED_NETWORK = f"{_BASE} -f docker-compose.shared-network.yml"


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
