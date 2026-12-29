"""Tests for the settings of the relays that ``resume`` sends to the droplet."""

import contextlib
import io
import subprocess

from cli.core.test_secret_files import StartServicesTestCase

_REMOTE_RELAYS_ENV = "/opt/test-project/.env.relays"


class TestResumePushesTheRelaySettings(StartServicesTestCase):
    """``.env.relays`` may have changed while the droplet was paused."""

    def setUp(self) -> None:
        super().setUp()
        self.record_remote_steps("cli.core")  # where ensure_shared_network calls ssh
        self.relays_env = self.project_dir / ".env.relays"

    def test_file_is_sent_before_the_services_start(self) -> None:
        self.relays_env.write_text("")
        self.run_resume()
        self.assertEqual(self.copies[_REMOTE_RELAYS_ENV], self.relays_env)
        self.assertLess(self.step_index(f"scp {_REMOTE_RELAYS_ENV}"), self.step_index(" up -d"))
        self.assertEqual(self.strict_steps, [])

    def test_nothing_is_sent_without_the_file(self) -> None:
        self.run_resume()
        self.assertNotIn(_REMOTE_RELAYS_ENV, self.copies)

    def test_failed_push_says_not_to_run_resume_again(self) -> None:
        self.relays_env.write_text("")
        self.failing_step = f"scp {_REMOTE_RELAYS_ENV}"
        with contextlib.redirect_stderr(io.StringIO()) as stderr, \
             self.assertRaises(subprocess.CalledProcessError):
            self.run_resume()
        self.assertIn("Do not run resume a second time", stderr.getvalue())
        self.assertNotIn(("DELETE", "/snapshots/1"), self.api_calls)
        self.assertTrue((self.project_dir / ".pause-state").exists())
