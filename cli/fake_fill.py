import argparse
import json
import sys

from cli import call_relayport_api
from cli.core import load_env

_ROUTE_MISSING_HINT = (
    "The fake-fill route does not exist on this stack. The relay registers it "
    "only while DEBUG_WEBHOOK_PATH is set, which the local stack does by "
    "default. To send to the local stack, run: make fake-fill"
)


def build_request_body(args: argparse.Namespace) -> dict[str, object]:
    """Translate the CLI arguments into the route's JSON body.

    Options left out are omitted, so the relay applies its own defaults
    (and generates fresh ids).
    """
    body: dict[str, object] = {"side": args.side}
    for option, field in (
        ("symbol", "symbol"),
        ("volume", "volume"),
        ("price", "price"),
        ("exec_id", "execId"),
        ("order_id", "orderId"),
    ):
        value = getattr(args, option, None)
        if value is not None:
            body[field] = value
    return body


def run(args: argparse.Namespace) -> None:
    load_env()

    # The stack comes from --env alone (default local): DEFAULT_CLI_ENV=prod
    # must not turn a bare `make fake-fill` into a made-up trade on the droplet.
    print(f"Sending a fake {args.side} fill to relay {args.relay} [{args.env}]...")

    data = call_relayport_api(
        f"/relays/{args.relay}/fake-fill",
        data=build_request_body(args),
        not_found_hint=_ROUTE_MISSING_HINT,
        cli_env=args.env,
    )
    print(json.dumps(data, indent=4))
    if isinstance(data, dict) and "error" in data:
        sys.exit(1)
