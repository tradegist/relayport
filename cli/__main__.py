#!/usr/bin/env python3
import argparse
import importlib
import sys

import cli  # noqa: F401  # imported for its side effect: triggers set_config()
from cli.core import CORE_MODULES, register_parsers

# Project-specific command → module mapping
_PROJECT_MODULES: dict[str, str] = {
    "check-local-env": "cli.check_local_env",
    "encryption-key": "cli.encryption_key",
    "fake-failing-days": "cli.fake_failing_days",
    "fake-fill": "cli.fake_fill",
    "poll": "cli.poll",
    "reset-db": "cli.reset_db",
    "test-webhook": "cli.test_webhook",
    "watermark-reset": "cli.watermark",
}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="RelayPort CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")

    # ── Core commands (shared across projects) ──
    register_parsers(sub)

    # ── Project-specific commands ──
    p = sub.add_parser("poll", help="Trigger an immediate poll")
    p.add_argument("relay", help="Relay name (e.g. ibkr)")
    p.add_argument("poll_idx", nargs="?", default="1", type=str,
                   help="Poller index (default: 1)")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="Stream container logs alongside the poll")
    p.add_argument("--replay", type=int, metavar="N",
                   help="Resend N trades even if already processed (for testing)")

    sub.add_parser("check-local-env",
                   help="Check that .env.local sets what the local stack needs")

    p = sub.add_parser(
        "fake-fill",
        help="Send a made-up fill to a relay's notifiers, at their real destinations "
             "unless DEBUG_WEBHOOK_PATH is set (local stack unless --env prod, which "
             "needs that variable)",
    )
    p.add_argument("--relay", default="ibkr", help="Relay name (default: ibkr)")
    p.add_argument("--side", default="buy", choices=["buy", "sell"],
                   help="Trade direction (default: buy)")
    p.add_argument("--symbol", help="Symbol (default: FAKE)")
    p.add_argument("--volume", type=float, help="Quantity, unsigned (default: 1)")
    p.add_argument("--price", type=float, help="Unit price (default: 100)")
    p.add_argument("--exec-id", help="Execution id (default: generated) — repeat one to send the same fill again")
    p.add_argument("--order-id", help="Order id (default: generated)")
    p.add_argument("--count", type=int, help="How many trades, in one payload (default: 1, at most 100)")
    p.add_argument("--env", default="local", choices=["local", "prod"],
                   help="Stack to send to (default: local; DEFAULT_CLI_ENV is ignored)")

    p = sub.add_parser(
        "fake-failing-days",
        help="Have the failing notifiers of a relay look as if they had failed for more "
             "days, to see the warning and the pause (local stack only)",
    )
    p.add_argument("--relay", default="ibkr", help="Relay name (default: ibkr)")
    p.add_argument("--days", type=int, required=True, help="How many days more (1 to 31)")
    p.add_argument("--env", default="local", choices=["local"],
                   help="The local stack is the only one that has this")

    p = sub.add_parser("encryption-key",
                       help="Create the key the relay encrypts stored secrets with")
    step = p.add_mutually_exclusive_group()
    step.add_argument("--change", action="store_true",
                      help="Replace the key, keeping the old one until --finish")
    step.add_argument("--finish", action="store_true",
                      help="Delete the previous key, if the relay no longer uses it")
    p.add_argument("--env", choices=["prod", "local", "e2e"],
                   help="Stack the key belongs to (default: CLI_ENV, DEFAULT_CLI_ENV, then prod)")

    p = sub.add_parser("reset-db", help="Drop dedup and metadata tables (fresh state)")
    p.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")

    p = sub.add_parser("test-webhook", help="Send sample trades to webhook endpoint")
    p.add_argument("poller", nargs="?", default="1", choices=["1", "2"],
                   help="Which poller's webhook URL (default: 1)")

    p = sub.add_parser("watermark-reset",
                       help="Reset existing timestamp watermark entries to now")
    p.add_argument("--relay", "--relays", dest="relays_flag",
                   action="extend", nargs="+", metavar="RELAY", default=None,
                   help="Relay name(s) to reset (default: all)")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    # Dynamic dispatch: each command module must expose a run(args) function.
    modules = {**CORE_MODULES, **_PROJECT_MODULES}
    module = importlib.import_module(modules[args.command])
    module.run(args)


if __name__ == "__main__":
    main()
