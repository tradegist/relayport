"""Tests for the fake-failing-days CLI command."""

import argparse
import io
import unittest
import unittest.mock

from cli.__main__ import main
from cli.fake_failing_days import run


def _args(**overrides: object) -> argparse.Namespace:
    return argparse.Namespace(**{"relay": "ibkr", "days": 6, "env": "local", **overrides})


@unittest.mock.patch("cli.fake_failing_days.load_env_of_stack")
@unittest.mock.patch("cli.fake_failing_days.call_relayport_api")
class TestRun(unittest.TestCase):
    def test_posts_to_the_local_stack_whatever_the_default_is(
        self, mock_api: unittest.mock.MagicMock, load: unittest.mock.MagicMock,
    ) -> None:
        mock_api.return_value = {"relay": "kraken", "notifierIds": ["n1"]}
        with unittest.mock.patch.dict(
            "os.environ", {"DEFAULT_CLI_ENV": "prod", "CLI_ENV": "prod"},
        ), unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            run(_args(relay="kraken"))
        self.assertEqual(mock_api.call_args.args, ("/relays/kraken/fake-failing-days",))
        self.assertEqual(mock_api.call_args.kwargs["data"], {"days": 6})
        self.assertEqual(mock_api.call_args.kwargs["cli_env"], "local")
        self.assertIn("make local-up", mock_api.call_args.kwargs["not_found_hint"])
        load.assert_called_once_with("local")
        self.assertIn("n1", out.getvalue())

    def test_error_response_exits_non_zero(
        self, mock_api: unittest.mock.MagicMock, _load: object,
    ) -> None:
        mock_api.return_value = {"error": "No enabled notifier of this relay is failing"}
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO), \
             self.assertRaises(SystemExit):
            run(_args())

    def test_prod_is_refused(
        self, mock_api: unittest.mock.MagicMock, load: unittest.mock.MagicMock,
    ) -> None:
        argv = ["cli", "fake-failing-days", "--days", "6", "--env", "prod"]
        with unittest.mock.patch("sys.argv", argv), \
             unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
             self.assertRaises(SystemExit):
            main()
        self.assertIn("invalid choice: 'prod'", err.getvalue())
        mock_api.assert_not_called()
        load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
