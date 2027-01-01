import argparse
import json
import sys

from cli import call_relayport_api
from cli.env_files import load_env_of_stack

_ROUTE_MISSING_HINT = (
    "The relay that answered has no fake-failing-days route: it exists on the local "
    "stack only, with the web console on. Start it again with: make local-up"
)


def run(args: argparse.Namespace) -> None:
    # Always the local stack, whatever DEFAULT_CLI_ENV says: --env takes no other.
    load_env_of_stack(args.env)
    print(f"Adding {args.days} failing day(s) to the failing notifiers of relay {args.relay}...")
    data = call_relayport_api(
        f"/relays/{args.relay}/fake-failing-days",
        data={"days": args.days},
        not_found_hint=_ROUTE_MISSING_HINT,
        cli_env=args.env,
    )
    print(json.dumps(data, indent=4))
    if isinstance(data, dict) and "error" in data:
        sys.exit(1)
