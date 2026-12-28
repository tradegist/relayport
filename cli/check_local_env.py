"""``check-local-env``: stop a make target of the local stack that .env.local is not ready for."""

import argparse

from cli.env_files import load_local_env


def run(args: argparse.Namespace) -> None:
    load_local_env()
