"""``make encryption-key``: create, change or finish changing the encryption key.

    (no flag)   create the key of a stack
    --change    put a new key in place and keep the old one as the previous key
    --finish    delete the previous key, once the relay says nothing uses it
"""

import argparse
import subprocess

from cli import REMOTE_DIR, get_cli_env
from cli.core import config, die, env, ssh_cmd
from cli.encryption_key_files import (
    KEY_DIRS,
    create_key_file,
    key_path,
    previous_key_path,
    read_droplet_key_digest,
    read_key_digest,
    remove_droplet_previous_key,
)
from cli.env_files import LOCAL_COMPOSE_COMMAND, load_env_of_stack
from relay_core.encryption.key_file import KEY_FILE_NAME, PREVIOUS_KEY_FILE_NAME

_CHECK_COMMAND = ["exec", "-T", "relays", "python", "-m", "relay_core.previous_key_check"]


def _create(stack: str) -> None:
    create_key_file(key_path(stack))
    print(f"Created {KEY_DIRS[stack]}/{KEY_FILE_NAME} [{stack}]")
    if stack == "prod":
        print("Keep a copy of this file outside this machine, for example in a password "
              "manager: without it the secrets the web console stores cannot be read.")


def _change(stack: str) -> None:
    current, previous = key_path(stack), previous_key_path(stack)
    if not current.exists():
        die(f"{KEY_DIRS[stack]}/{KEY_FILE_NAME} does not exist: there is no key to change")
    read_key_digest(current)
    if previous.exists():
        die(f"{KEY_DIRS[stack]}/{PREVIOUS_KEY_FILE_NAME} exists: the last key change is not "
            f"finished. Run: make encryption-key ENV={stack} FINISH=1")
    # A crash between the two leaves no current key, and the command without a
    # flag then creates the new one.
    current.rename(previous)
    _create(stack)
    print("The old key is kept next to it. The relay needs both to encrypt again what it "
          f"stored:\n  1. make sync ENV={stack}\n  2. make encryption-key ENV={stack} FINISH=1")


def _ask_relay_if_previous_key_is_used(stack: str, droplet_ip: str) -> bool:
    try:
        if stack == "prod":
            result = ssh_cmd(
                droplet_ip, f"cd {REMOTE_DIR} && docker compose -f docker-compose.yml {' '.join(_CHECK_COMMAND)}",
                capture=True,
            )
        else:
            result = subprocess.run(
                [*LOCAL_COMPOSE_COMMAND, *_CHECK_COMMAND],
                cwd=config().project_dir, capture_output=True, text=True, check=True,
            )
    except subprocess.CalledProcessError:
        die("The relay could not be asked if the previous key is still used, so it was "
            f"kept. Is the relay running? See: make logs ENV={stack}")
    answer = result.stdout.strip()
    if answer not in ("used", "unused"):
        die("The relay gave an unexpected answer when asked if the previous key is still "
            "used, so it was kept")
    return answer == "used"


def _finish(stack: str) -> None:
    current_digest = read_key_digest(key_path(stack))
    droplet_ip = ""
    if stack == "prod":
        droplet_ip = env("DROPLET_IP")
        try:
            droplet_digest = read_droplet_key_digest(droplet_ip)
        except subprocess.CalledProcessError:
            die("The droplet could not be asked which key it has, so the previous key was kept")
        if droplet_digest != current_digest:
            die("The droplet does not have the new key yet, so the previous key was kept. "
                "Run: make sync ENV=prod")
    if _ask_relay_if_previous_key_is_used(stack, droplet_ip):
        die("The relay still uses the previous key, so it was kept. "
            f"Run: make sync ENV={stack}, then try again")
    # Removed in every case: a droplet can hold a previous key this machine no longer has.
    has_local_previous_key = previous_key_path(stack).exists()
    if stack == "prod":
        remove_droplet_previous_key(droplet_ip)
    previous_key_path(stack).unlink(missing_ok=True)
    if has_local_previous_key:
        print(f"Deleted the previous key [{stack}]. Backups made before the key change still "
              "need it: keep your own copy for as long as you keep them.")
    else:
        on_droplet = " Any previous key on the droplet was removed." if stack == "prod" else ""
        print(f"There was no previous key on this machine [{stack}]: no key change to "
              f"finish.{on_droplet}")


def run(args: argparse.Namespace) -> None:
    stack: str = args.env or get_cli_env()
    # On this machine only --finish needs the env file: it asks the local relay.
    if stack == "prod" or (stack == "local" and args.finish):
        load_env_of_stack(stack)
    if stack == "e2e" and (args.change or args.finish):
        die("The E2E stack's key can only be created")
    if args.change:
        _change(stack)
    elif args.finish:
        _finish(stack)
    else:
        _create(stack)
