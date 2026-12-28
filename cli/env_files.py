"""Which env files each stack reads.

    prod    .env.droplet, .env and .env.relays, through ``cli.core.load_env()``
    local   .env.local and nothing else, so that no production value reaches it
"""

from pathlib import Path

from cli.core import config, die, load_env
from relay_core.console.settings import is_web_console_enabled

LOCAL_ENV_FILE = ".env.local"
_LOCAL_ENV_TEMPLATE = "env_examples/env.local"

# How every command addresses the local stack, from the project directory. The
# Makefile's LOCAL_COMPOSE is the same command. Without --env-file, Compose
# fills the ${VAR} of the compose files from .env.
LOCAL_COMPOSE_COMMAND = (
    "docker", "compose",
    "-f", "docker-compose.yml", "-f", "docker-compose.local.yml",
    "--env-file", LOCAL_ENV_FILE,
)

# docker-compose.yml refuses to run without these, whatever services are started.
_REQUIRED_LOCAL_VARS = ("API_TOKEN", "MD_API_TOKEN", "SITE_DOMAIN")


def read_env_file(path: Path) -> dict[str, str]:
    """Return the variables an env file sets, without loading them. Empty if there is no file."""
    if not path.exists():
        return {}
    variables: dict[str, str] = {}
    for line in path.read_text().splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and not name.startswith("#"):
            variables[name.strip()] = value.strip()
    return variables


def load_local_env() -> None:
    """Load .env.local into ``os.environ``. Exits if it lacks what the local stack needs."""
    project_dir = config().project_dir
    path = project_dir / LOCAL_ENV_FILE
    if not path.exists():
        die(f"{LOCAL_ENV_FILE} not found: the local stack reads its settings from it. "
            f"Run: cp {_LOCAL_ENV_TEMPLATE} {LOCAL_ENV_FILE}")
    load_env(path)

    required = list(_REQUIRED_LOCAL_VARS)
    if is_web_console_enabled():
        required.append("CONSOLE_PASSWORD")
    variables = read_env_file(path)
    missing = [name for name in required if not variables.get(name)]
    if missing:
        template = read_env_file(project_dir / _LOCAL_ENV_TEMPLATE)
        lines = "\n".join(f"  {name}={template.get(name, '')}" for name in missing)
        die(f"{LOCAL_ENV_FILE} does not set {', '.join(missing)}. The local stack reads no other "
            f"env file. Add these lines to it, or values of your own:\n{lines}")


def load_env_of_stack(stack: str) -> None:
    """Load the env files of the stack a command targets, and of no other."""
    if stack == "local":
        load_local_env()
    else:
        load_env()
