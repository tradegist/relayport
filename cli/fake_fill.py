import argparse
import json
import sys

from cli import call_relayport_api
from cli.env_files import load_env_of_stack

# Shown, per stack (--env), when the route itself is missing: the relay
# registers it on the local stack, and elsewhere only while DEBUG_WEBHOOK_PATH
# is set.
_ROUTE_MISSING_HINTS = {
    "local": (
        "The relay that answered has no fake-fill route, so it was not started as "
        "the local stack (docker-compose.local.yml passes --local-stack). Start it "
        "again with: make local-up"
    ),
    "prod": (
        "The fake-fill route does not exist on this stack. The relay registers it "
        "only while DEBUG_WEBHOOK_PATH is set, which sends every notifier to the "
        "debug inbox. To send to the local stack, run: make fake-fill"
    ),
}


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
        ("count", "count"),
    ):
        value = getattr(args, option, None)
        if value is not None:
            body[field] = value
    return body


def run(args: argparse.Namespace) -> None:
    # The stack comes from --env alone (default local): DEFAULT_CLI_ENV=prod
    # must not turn a bare `make fake-fill` into a made-up trade on the droplet.
    load_env_of_stack(args.env)
    fills = "fill" if args.count in (None, 1) else f"fills ({args.count})"
    print(f"Sending fake {args.side} {fills} to relay {args.relay} [{args.env}]...")

    data = call_relayport_api(
        f"/relays/{args.relay}/fake-fill",
        data=build_request_body(args),
        not_found_hint=_ROUTE_MISSING_HINTS[args.env],
        cli_env=args.env,
    )
    print(json.dumps(data, indent=4))
    if isinstance(data, dict) and "error" in data:
        sys.exit(1)
