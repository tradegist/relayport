"""The encryption key files on this machine and on the droplet.

The relay encrypts what the web console stores with a key it reads from a
mounted file. Each stack has its own directory for it, all gitignored, and
only the one of the droplet is ever pushed.

A key is never printed, and no error message shows what a file holds. Two keys
are compared by their SHA-256: a key is 32 random bytes, so its hash does not
help anyone to find it.
"""

import contextlib
import hashlib
import os
import shlex
import stat
import tempfile
from pathlib import Path

from cli.core import config, die, ssh_cmd
from relay_core.console.settings import is_web_console_enabled
from relay_core.encryption.key_file import (
    KEY_FILE_NAME,
    KEY_LENGTH_BYTES,
    PREVIOUS_KEY_FILE_NAME,
    InvalidKeyFileError,
    decode_key_text,
    generate_key_text,
)

# Stack → directory of its key files, mounted by the matching compose file.
KEY_DIRS = {
    "prod": ".secrets",
    "local": ".secrets.local",
    "e2e": ".secrets.test",
}


def key_path(stack: str) -> Path:
    return config().project_dir / KEY_DIRS[stack] / KEY_FILE_NAME


def previous_key_path(stack: str) -> Path:
    return config().project_dir / KEY_DIRS[stack] / PREVIOUS_KEY_FILE_NAME


def _describe(path: Path) -> str:
    return f"{path.parent.name}/{path.name}"


# ── On this machine ─────────────────────────────────────────────────


def read_key_digest(path: Path) -> str:
    """Return the SHA-256 of the key in *path*. Exits when it holds no usable key."""
    name = _describe(path)
    try:
        mode = path.stat().st_mode
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        die(f"{name} cannot be read ({type(exc).__name__})")
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        die(f"{name} can be opened by other users of this machine — run: chmod 600 {name}")
    try:
        return hashlib.sha256(decode_key_text(text)).hexdigest()
    except InvalidKeyFileError as exc:
        die(f"{name} does not hold an encryption key: {exc}. Restore your copy of it")


def create_key_file(path: Path) -> None:
    """Create a new key in *path*, readable by its owner only. Never replaces a file."""
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        # Written under another name first, then linked: the key file is
        # complete or absent, and os.link refuses a name that is taken.
        descriptor, incoming = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    except OSError as exc:
        die(f"Cannot write in {path.parent.name}/ ({type(exc).__name__}): check who owns it")
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as file:
            file.write(generate_key_text())
            file.flush()
            os.fsync(file.fileno())
        os.link(incoming, path)
    except FileExistsError:
        die(f"{_describe(path)} exists already, and a key is never overwritten")
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(incoming)


# ── On the droplet ──────────────────────────────────────────────────

_ABSENT = "absent"
_NOT_A_KEY = "not-a-key"


def _remote_key_path(name: str) -> str:
    return f"{config().remote_dir}/{KEY_DIRS['prod']}/{name}"


def read_droplet_key_digest(droplet_ip: str, *, strict_host_check: bool = True) -> str | None:
    """Return the SHA-256 of the droplet's key, or None when it has no usable one.

    The remote command says so in words when there is no key. A connection
    that fails raises ``CalledProcessError``, and any other answer exits:
    neither may be taken for a droplet without a key.
    """
    path = shlex.quote(_remote_key_path(KEY_FILE_NAME))
    command = (
        f"if [ ! -e {path} ]; then echo {_ABSENT}; "
        f"elif base64 -d < {path} >/dev/null 2>&1 "
        f"&& [ \"$(base64 -d < {path} | wc -c)\" -eq {KEY_LENGTH_BYTES} ]; "
        f"then base64 -d < {path} | sha256sum | cut -d ' ' -f 1; "
        f"else echo {_NOT_A_KEY}; fi"
    )
    answer = ssh_cmd(
        droplet_ip, command, strict_host_check=strict_host_check, capture=True,
    ).stdout.strip()
    if answer in (_ABSENT, _NOT_A_KEY):
        return None
    if len(answer) != 64 or not set(answer) <= set("0123456789abcdef"):
        die("The droplet gave an unexpected answer when asked for its encryption key. "
            "Nothing was replaced")
    return answer


def remove_droplet_previous_key(droplet_ip: str) -> None:
    ssh_cmd(droplet_ip, f"rm -f {shlex.quote(_remote_key_path(PREVIOUS_KEY_FILE_NAME))}")


# ── What deploy, sync and resume call (see CoreConfig) ──────────────


def find_key_files_to_push() -> list[str]:
    """Return the key files to push: none with the web console off.

    The previous key goes first. The relay may restart at any moment, and with
    the new key alone it could not read what it stored.
    """
    try:
        if not is_web_console_enabled():
            return []
    except SystemExit as exc:
        die(f"{exc} — check .env")
    if not key_path("prod").exists():
        die(f"WEB_CONSOLE_ENABLED is on and {_describe(key_path('prod'))} does not exist. "
            "The relay needs this key for the secrets it stores. If this deployment had "
            "a key, restore your copy of it; otherwise create one: "
            "make encryption-key ENV=prod")
    current = read_key_digest(key_path("prod"))
    if not previous_key_path("prod").exists():
        return [KEY_FILE_NAME]
    if read_key_digest(previous_key_path("prod")) == current:
        die(f"{_describe(key_path('prod'))} and {_describe(previous_key_path('prod'))} "
            "hold the same key")
    return [PREVIOUS_KEY_FILE_NAME, KEY_FILE_NAME]


def check_droplet_key(droplet_ip: str, strict_host_check: bool) -> None:
    """Exit when the droplet uses a key this machine does not have.

    Replacing it would leave the relay unable to read what it stored.
    """
    droplet_digest = read_droplet_key_digest(droplet_ip, strict_host_check=strict_host_check)
    if droplet_digest is None:
        return
    known_digests = [read_key_digest(key_path("prod"))]
    if previous_key_path("prod").exists():
        known_digests.append(read_key_digest(previous_key_path("prod")))
    if droplet_digest not in known_digests:
        die("The droplet uses another encryption key than the one in "
            f"{_describe(key_path('prod'))}. Nothing was replaced: with another key the "
            "relay could not read the secrets it stored. Restore the key this deployment "
            "was made with. To change the key, start from that one: "
            "make encryption-key ENV=prod CHANGE=1")

