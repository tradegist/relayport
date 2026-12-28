"""Tests for the fake-fill CLI command."""

import argparse
import io
import unittest
import unittest.mock

from cli.fake_fill import build_request_body, run


def _args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "relay": "ibkr", "side": "buy", "symbol": None, "volume": None,
        "price": None, "exec_id": None, "order_id": None, "env": "local",
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class TestBuildRequestBody(unittest.TestCase):
    def test_options_left_out_are_omitted(self) -> None:
        """The relay then applies its defaults and generates fresh ids."""
        self.assertEqual(build_request_body(_args()), {"side": "buy"})

    def test_options_map_to_the_route_fields(self) -> None:
        body = build_request_body(_args(
            side="sell", symbol="ACME", volume=3.0, price=50.5,
            exec_id="FAKE-1", order_id="ORD-1",
        ))
        self.assertEqual(body, {
            "side": "sell", "symbol": "ACME", "volume": 3.0, "price": 50.5,
            "execId": "FAKE-1", "orderId": "ORD-1",
        })


@unittest.mock.patch("cli.fake_fill.load_env_of_stack")
@unittest.mock.patch("cli.fake_fill.call_relayport_api")
class TestRun(unittest.TestCase):
    def test_posts_to_the_relay_route(
        self, mock_api: unittest.mock.MagicMock, _load: object,
    ) -> None:
        mock_api.return_value = {"relay": "kraken", "execId": "FAKE-EXEC-1"}
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            run(_args(relay="kraken", side="sell"))
        mock_api.assert_called_once()
        self.assertEqual(mock_api.call_args.args, ("/relays/kraken/fake-fill",))
        self.assertEqual(mock_api.call_args.kwargs["data"], {"side": "sell"})
        self.assertIn("DEBUG_WEBHOOK_PATH", mock_api.call_args.kwargs["not_found_hint"])
        self.assertEqual(mock_api.call_args.kwargs["cli_env"], "local")
        self.assertIn("FAKE-EXEC-1", out.getvalue())

    def test_env_option_picks_the_stack(
        self, mock_api: unittest.mock.MagicMock, load: unittest.mock.MagicMock,
    ) -> None:
        """The stack comes from --env, never from DEFAULT_CLI_ENV."""
        mock_api.return_value = {"relay": "ibkr"}
        with unittest.mock.patch.dict(
            "os.environ", {"DEFAULT_CLI_ENV": "local", "CLI_ENV": "local"},
        ), unittest.mock.patch("sys.stdout", new_callable=io.StringIO):
            run(_args(env="prod"))
        self.assertEqual(mock_api.call_args.kwargs["cli_env"], "prod")
        load.assert_called_once_with("prod")

    def test_local_route_missing_hint_says_what_to_set(
        self, mock_api: unittest.mock.MagicMock, _load: object,
    ) -> None:
        """`make fake-fill` is the command that just failed: name the setting instead."""
        mock_api.return_value = {"relay": "ibkr"}
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO):
            run(_args(env="local"))
        hint = mock_api.call_args.kwargs["not_found_hint"]
        self.assertIn("DEBUG_WEBHOOK_PATH in .env.local", hint)
        self.assertNotIn("make fake-fill", hint)

    def test_prod_route_missing_hint_points_to_the_local_stack(
        self, mock_api: unittest.mock.MagicMock, _load: object,
    ) -> None:
        mock_api.return_value = {"relay": "ibkr"}
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO):
            run(_args(env="prod"))
        hint = mock_api.call_args.kwargs["not_found_hint"]
        self.assertIn("DEBUG_WEBHOOK_PATH", hint)
        self.assertIn("make fake-fill", hint)

    def test_error_response_exits_non_zero(
        self, mock_api: unittest.mock.MagicMock, _load: object,
    ) -> None:
        mock_api.return_value = {"error": "Every notifier failed"}
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
             self.assertRaises(SystemExit) as raised:
            run(_args())
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("Every notifier failed", out.getvalue())
