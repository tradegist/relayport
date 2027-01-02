---
applyTo: "cli/**,Makefile,docker-compose*.yml,env_examples/**,terraform/**"
---

# `cli/` — Operator CLI

Stdlib-only Python CLI for deploying and operating the relay stack. Invoked via `python3 -m cli <command>` or `make`.

## Makefile must mirror CLI arguments

- When adding a new parameter to a `cli/` command, always add the corresponding `$(if $(VAR),--flag $(VAR))` to the Makefile target so `make <target> VAR=value` works.
- **CLI parameters that are optional in the Makefile must be named flags (`--currency`, `--exchange`), never positional args.** When the Makefile uses `$(if $(VAR),...)`, omitting `VAR` omits the entire argument — if the CLI parameter is positional, downstream args shift into the wrong position and get silently misparsed.

## Environment Files

Configuration is split into five env files to separate concerns:

- **`.env`** — App-level config: `SITE_DOMAIN`, `API_TOKEN`, `NOTIFIERS`, `RELAYS`, `POLL_INTERVAL`, listener settings, web console (`WEB_CONSOLE_ENABLED`, `CONSOLE_USER`, `CONSOLE_PASSWORD`, `CONSOLE_PUBLIC_URL`). Injected into the `relays` container via `env_file:` in `docker-compose.yml`. Pushed to the droplet by `make sync` / `make deploy`.
- **`.env.relays`** — Relay-prefixed env vars: `IBKR_FLEX_TOKEN`, `IBKR_FLEX_QUERY_ID`, relay-specific overrides (`IBKR_NOTIFIERS`, `IBKR_TARGET_WEBHOOK_URL`), and the Google OAuth client (`GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`). Injected via `env_file:` (`required: false`).
- **`.env.droplet`** — Developer-machine-only vars (never pushed): `DEPLOY_MODE`, `DO_API_TOKEN`, `DROPLET_IP`, `SSH_KEY`, `DROPLET_SIZE`, `DEFAULT_CLI_ENV`. Only read by `cli/` and the Makefile.
- **`.env.test`** — E2E test config. Used only in `docker-compose.test.yml` via `env_file: !override`.
- **`.env.local`** — Everything the local stack reads: none of the other files reaches it. Never pushed. See "Local Development" below.

Templates live in `env_examples/`. `make setup` copies them to `.<name>` if missing.

## Encryption key files (MANDATORY)

The web console's encryption key is a file, never an env var: `.env` reaches several containers and `docker inspect` shows variables. `cli/encryption_key_files.py` holds the paths and the checks, `cli/encryption_key.py` the command.

- **One gitignored directory per stack**: `.secrets/` (droplet), `.secrets.local/`, `.secrets.test/`. Compose mounts it read-only at `/run/relayport-secrets` in `relays` only. Mount the directory, not the file: a missing file would be created as a directory, and with the console off it is empty.
- **`make encryption-key` never overwrites and never prints a key.** `CHANGE=1` keeps the old key as `encryption_key.previous`, `FINISH=1` deletes it on both sides after the relay said nothing uses it. It follows `ENV` / `DEFAULT_CLI_ENV`. `make dev`, `make e2e-up` and `make e2e-run` create the key of their stack through a file rule.
- **Every command that starts services on the droplet handles the key the same way**, through `cli/core/secret_files.py` and three `CoreConfig` fields (`secret_dir`, `secret_files_fn`, `check_droplet_secret_files_fn`): check the local files, compare with the droplet **before anything is transferred**, push before the services start. A new such command must do the same.
- **Never replace a key the droplet uses with another one.** `check_droplet_key` compares SHA-256 digests. An SSH failure or an unexpected answer stops the command: only the words the remote command prints mean "no key".
- **A pushed file appears complete or not at all** (copied under another name, made owner-only, renamed), and the previous key goes before the new one: the relay may restart at any moment.
- **The main rsync excludes the directory by name.** `--delete` can remove a gitignored path on the droplet (see "Web console bundle").
- With the console off nothing is checked, pushed or removed.

## Local Development

- **`.venv`** is the project's virtual environment. Created by `make setup` using Homebrew Python.
- **Auto-activation** via a `chpwd` hook in `~/.zshrc`.
- **`make setup`** creates `.venv` (if missing), installs all deps (`requirements-dev.txt` + `services/relay_core/requirements.txt`), writes a `.pth` file (`relayport.pth` adds `services/debug/`, `services/`, `services/relay_core/` to `sys.path`), and copies `env_examples/*` → `.<name>`. Auto-heals a broken `.venv` after a Python upgrade by detecting a missing `pip` import and rebuilding.
- **`.venv/` is gitignored.**
- **`docker-compose.local.yml`** adds bind mounts that shadow the `COPY`'d files in the image with your local source tree (`:ro`). Code changes are visible on container restart — no rebuild needed.
- **`make dev` is the local dev session**: the local stack, `docker compose watch` (the `develop.watch` rules in `docker-compose.local.yml`, `action: restart`) restarting a service when its source changes, and the web console's Vite dev server — one foreground command, Ctrl-C stops all three and takes the stack down unless it was already up. Watch rules ignore `test_*.py`, `tests/` and `__pycache__/`; add a `develop.watch` entry when a service gains a new bind-mounted source directory.
- **The local stack reads `.env.local` and nothing else (MANDATORY).** No value of `.env`, `.env.relays` or `.env.droplet` may reach it: a production webhook, broker account or token is used locally only when the developer copies it into `.env.local`. Four places keep this true, and `cli/test_env_files.py` checks them with made-up files:
  - `env_file: !override` on each service of `docker-compose.local.yml` that has an `env_file` in `docker-compose.yml`. Without `!override` Compose adds the file to the production ones.
  - `--env-file .env.local` in every Compose command, which fills the `${VAR}` of the compose files. Left out, Compose reads `.env`. The command is written twice, `LOCAL_COMPOSE` in the Makefile and `LOCAL_COMPOSE_COMMAND` in `cli/env_files.py`: never spell it out elsewhere.
  - `env_files.load_env_of_stack(stack)` in every CLI command that can target the local stack, never `load_env()`: that one reads the production files.
  - No recipe of the Makefile sources `.env` before a local Compose command, except in a subshell: Compose prefers an exported variable to its `--env-file`.
- **The local stack publishes its ports on `127.0.0.1` only (MANDATORY).** The tokens and the password of the template are committed, so they are public: a port of `docker-compose.local.yml` written without the `127.0.0.1:` prefix listens on every network interface and lets anyone on the network use them. `cli/test_env_files.py` checks every port of the file.
- **`.env.local` must set `API_TOKEN`, `MD_API_TOKEN` and `SITE_DOMAIN`** (`docker-compose.yml` refuses to run without them), and `CONSOLE_PASSWORD` with the web console on. `check-local-env` stops every local target when one is missing, names it and prints the template's line. `make dev`, `make local-up` and `make local-down` create a missing file from the template, and never change an existing one.
- **The template (`env_examples/env.local`) must leave a fresh local stack with no outside effect.** `RELAYS=` loads no relay, so no broker is polled and no listener connects (the API and console still run); no notifier and no alert email is configured, so nothing leaves until the developer adds a notifier. It also sets `FAKE_FILL_RELAYS=ibkr` (a relay loaded without its broker adapter, for `make fake-fill`) and short `DELIVERY_RETRY_DELAYS_S`. `DEBUG_WEBHOOK_PATH` is there as a comment: the option that sends everything to the local debug inbox, to be advised wherever a real relay is connected locally, whose real trades would otherwise reach the local notifiers' destinations. The `relays` container exits at startup when `FAKE_FILL_RELAYS` names a relay also in `RELAYS`, so every instruction to change one of those lines must say so. When something with an outside effect is on by default, add the line that turns it off to the template in the same change.
- **Only `docker-compose.local.yml` passes `--local-stack` to the relay (MANDATORY).** With it, made-up fills go to the notifiers' real destinations; on the droplet they must never reach one. It is an argument because an env file cannot add one: never turn it into a variable, never build the `command` from a `${VAR}`, never pass it in another compose file or in the image. The local `command` is the image's `CMD` plus the argument: change both. `cli/test_env_files.py` checks this, also with every env file copied to the wrong place.
- **`make sync` respects `DEFAULT_CLI_ENV`.** `local` → restart local compose stack. `prod` (default) → full CLI sync to the droplet. Override per-command with `ENV=local` or `ENV=prod`.
- **`make logs` also respects `DEFAULT_CLI_ENV`.** `make logs S=debug` streams local container logs when local, droplet logs when prod.
- **The target stack is read in one place and validated.** `cli.get_cli_env()` returns `local` or `prod` from `CLI_ENV` (set per command by the Makefile from `ENV=`), then `DEFAULT_CLI_ENV`, then `prod`; any other value exits, and `_RESOLVE_ENV` in the Makefile rejects it too. A typo must never fall through to the droplet. It reads `DEFAULT_CLI_ENV` from `.env.droplet` or `.env` without loading them: call it first, load the env of the stack it names, then pass that stack to `call_relayport_api()`. Say "CLI env" for this, never "relay env": a relay is a broker adapter.
- **`make fake-fill` does not.** It sends to the local stack unless `ENV=prod` is passed (`--env`, default `local`): a development command must not reach the droplet because `DEFAULT_CLI_ENV=prod`. Give any new development-only command the same default. With `ENV=prod` the route exists only while `DEBUG_WEBHOOK_PATH` is set on the droplet, and the fill then goes to the debug inbox. `make fake-failing-days` has no `ENV=prod` at all: its route exists on the local stack only.

## Deployment Modes

Controlled by `DEPLOY_MODE` in `.env.droplet` (required, validated before any deploy or sync).

### Standalone Mode (`DEPLOY_MODE=standalone`)

- Set `DO_API_TOKEN` in `.env.droplet`. `make deploy` runs Terraform to create a droplet + firewall + reserved IP, then the CLI rsyncs project files, pushes `.env` + `.env.relays`, and runs `docker compose up -d --build`.
- Terraform only creates infrastructure — cloud-init creates a 2 GB swap file, installs Docker and creates the project directory. The CLI handles all file transfer and service startup.
- **`cloud-init.sh` only runs when a droplet is created.** The droplet resource sets `lifecycle { ignore_changes = [user_data] }` because DigitalOcean can't change `user_data` in place — without it, any edit to `cloud-init.sh` would make the next `make deploy` (`terraform apply -auto-approve`) destroy and recreate the droplet. Apply cloud-init changes to an existing droplet by hand over SSH.
- After deploy, add `DROPLET_IP` from terraform output to `.env.droplet` for `make sync`.
- `DO_API_TOKEN` can be removed after first deploy. Mode is determined by `DEPLOY_MODE`, not by token presence.

### Shared Mode (`DEPLOY_MODE=shared`)

- Set `DROPLET_IP` and `SSH_KEY` in `.env.droplet` (no `DO_API_TOKEN` needed). Set `SHARED_NETWORK` in `.env` — **required**; CLI fails fast with a clear error if unset.
- `make deploy` rsyncs files, pushes `.env` + `.env.relays`, ensures the shared Docker network exists on the droplet, and starts services with the `docker-compose.shared.yml` + `docker-compose.shared-network.yml` overlays.
- `docker-compose.shared.yml` disables Caddy (the host project runs it). `docker-compose.shared-network.yml` marks the shared network as `external: true`.
- Caddy snippet files must be deployed to the host project's Caddy to enable routing.
- `make sync` uses both overlays automatically.

### Shared Network (`SHARED_NETWORK`)

- Base `docker-compose.yml` uses `name: ${SHARED_NETWORK:-${COMPOSE_PROJECT_NAME}_default}` on the default network. Unset → isolated project-scoped network, under the name Compose gives it by default. The fallback must not be empty: Compose v5 passes an empty name on to Docker, which refuses it. Set → CLI **always** applies `docker-compose.shared-network.yml`, which adds `external: true` on top.
- `SHARED_NETWORK` may live in either `.env` or `.env.droplet`. The CLI loads both and explicitly injects `SHARED_NETWORK='<value>'` into the remote `docker compose` command env via `shared_network_compose_env()`. Shell-env precedence beats the droplet's `.env`. `.env` is recommended since it's the only file scp'd to the droplet (manual `docker compose up` will also find it).
- **The CLI is the network owner.** Before `docker compose up`, `cli/core/__init__.py::ensure_shared_network` runs `docker network inspect <name> >/dev/null 2>&1 || docker network create <name>` on the droplet. Idempotent. Removes any ordering dependency between projects.
- **Running `docker compose up` manually on the droplet bypasses the CLI's overlay assembly** and re-introduces the "network was not created for project X" warning. Always go through `make sync` / `make deploy` for production operations.

## Droplet Sizing

- **`DROPLET_SIZE`** sets the DigitalOcean droplet slug directly (e.g. `s-1vcpu-512mb`).
- `cli/__init__.py::_droplet_size()` reads `DROPLET_SIZE`. `cli/core/resume.py` uses `cfg.droplet_size()` which delegates to the same getter.

## Deployment Model (MANDATORY)

- **`make sync LOCAL_FILES=1` uses rsync** to transfer files from the local working tree to `/opt/relayport/` on the droplet. Does NOT use git on the droplet — no clone, no deploy keys, no GitHub access needed from the server.
- **Guards:** Must be on `main` branch with a clean working tree. Ensures rsync deploys a known committed state. `_run_checks` looks at the tree again after `make lint`, which formats files: if any changed, the deploy stops and names them, to be committed first.
- **`--delete` flag:** rsync removes files on the droplet that no longer exist locally. Correct for renames/deletions, dangerous for server-generated files.
- **Invariant: the project directory (`/opt/relayport/`) contains only source files.** No service or container may write into the project directory. All runtime-generated data (databases, caches, logs, certificates) MUST use Docker named volumes (`dedup-data:/data/dedup`, `relay-meta:/data/meta`, `relay-logs:/data/logs`, `relay-config:/data/config`, `caddy-data:/data`). Docker volumes live under `/var/lib/docker/volumes/`, safe from rsync `--delete`. A path inside the container that is not on a volume is wiped on every deploy (containers are recreated) — the fill audit log lost its history that way until `relay-logs` was added.
- **When adding new runtime data**, create a Docker named volume in `docker-compose.yml` and mount it. Never write to a path inside `/opt/relayport/`.
- **`.deployed-sha`** is the only file the CLI writes on the server inside the project directory, next to the pushed env files and `.secrets/`. Written by `cli/sync.py` after each `--local-files` sync; excluded from rsync `--delete`. Records the deployed commit SHA.
- **Built artifacts are the one other non-source content there** — today the web console bundle, `services/console_ui/dist/`. It is gitignored, so the main rsync does not send it; `_sync_local_files` sends each directory in `CoreConfig.artifact_dirs` with a second rsync. See "Web console bundle" below.
- **rsync exclusions:** `.git/`, `.env`, `.env.relays`, `.env.droplet`, `.env.test`, `.deployed-sha`, `.secrets/`, and everything in `.gitignore` (via `--filter ':- .gitignore'`) — which is what keeps `.env.local` off the droplet.

## Web console bundle (MANDATORY)

- **The droplet never builds the web console.** No `npm`, no `node_modules`, no build stage in `services/console_ui/Dockerfile`. The bundle is built on the developer machine and only `services/console_ui/dist/` is shipped.
- **Two `CoreConfig` fields** (generic, in `cli/core/`): `build_artifacts_fn` builds, `artifact_dirs` lists what to ship. `_run_checks` calls the build as its **last** step — after typecheck, lint and tests, before anything is transferred or provisioned (a standalone `make deploy` runs Terraform between the checks and the rsync, so a build inside `_sync_local_files` could fail with the droplet half-provisioned). `_sync_local_files` verifies every listed directory exists **before** the first transfer, then ships each after the main rsync.
- **Ship the bundle on every file-syncing deploy — never "only when it changed" and never only when the console is on.** The main rsync's `--delete` removes the previous `dist/` on the droplet under macOS's `openrsync` (the `.gitignore` filter rules are not applied on the receiving side; `.deployed-sha` survives because it has its own `--exclude`). Skipping the second rsync would leave the droplet without a bundle.
- **`_build_console_bundle`** (`cli/__init__.py`) runs `npm ci` then `npm run build` in `services/console_ui/`. `npm ci` installs exactly what `package-lock.json` pins. Both run with `_build_env()` — only `PATH`, `HOME`, locale, proxy and npm settings. **Never pass the CLI's `os.environ` to the build**: after `load_env()` it holds every secret in `.env`, and Vite embeds any `VITE_*` variable in the public bundle.
- **The `console` service is behind a Compose profile**, activated by `_compose_profiles()` when `WEB_CONSOLE_ENABLED` is on. Use a profile, not `deploy.replicas`, for a service whose image needs a pre-built artifact: Compose builds a scale-zero service on `up --build`, which fails without a bundle (the E2E and local stacks have none); a service behind an inactive profile is not built at all.
- **The `user_code_sandbox` service has a profile of its own**, activated by the same function when the web console is on **and** `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` are both set. They are in `.env.relays`, which `load_env()` reads before any command computes the profiles. With only one of them, or without a valid `CONSOLE_PUBLIC_URL`, the command stops: the relay would not start. `_get_droplet_google_settings()` also refuses a `localhost` address for the droplet, and `_pre_sync_hook` warns when the address is not on `SITE_DOMAIN`. These messages never repeat the address. Unlike the console, its image runs `npm ci` where it is built, on the droplet too: two small locked packages, no install script, no build step. The local and E2E stacks clear the profile (`profiles: !reset []`) and always start it.
- **Turning the flag off does not remove the container.** `docker compose up` leaves a container whose profile is no longer active. The API stops (the relay no longer registers it); the static UI keeps being served until `docker compose rm -sf console` on the droplet. The same goes for `user_code_sandbox`.
- Plain `make sync` neither builds nor ships the bundle. If the `console` image is missing (flag just turned on), Compose builds it from the `dist/` left by the last file-syncing deploy.
- **`make lint`, `make typecheck` and `make test` include the console** (`console-lint`, `console-typecheck`, `console-test`), so `_run_checks` covers the UI. Those targets install `node_modules` on first use and need `npm` on PATH.

## Post-Deploy Sanity Check

- After every `make sync LOCAL_FILES=1` and `make deploy`, the CLI runs a best-effort sanity check: SSHes into the droplet from Python (using the existing `ssh_cmd` helper), captures `docker compose ps` + recent logs (`--since 5m --tail 100` — note `--tail` is **per service**, so the total is capped to 50,000 characters before being sent to claude), then pipes the captured text via stdin to `claude --print --model claude-sonnet-4-6` for summarization. Claude runs with **no tools** — pure text-in / text-out, so there's no permission bypass and no risk of agent-driven shell execution.
- **Best-effort only.** Failures never abort the deploy. Skipped gracefully when: `claude` CLI not on PATH, SSH fails, network/auth/rate-limit errors (non-zero exit), or the claude call hangs (60s timeout).
- **Opt-out:** `SKIP_POST_DEPLOY_CHECK=1` env var, `--skip-post-check` CLI flag, or `make sync SKIP_POST_CHECK=1` / `make deploy SKIP_POST_CHECK=1`.
- Plain `make sync` (without `LOCAL_FILES=1`) does not trigger the check — only file-syncing deploys do.
- **Run on demand:** `make sanity-check-deployment` (or `python3 -m cli sanity-check-deployment`) runs the same check without a sync/deploy. Useful for ad-hoc "is the droplet OK right now?" probes. **Ignores `SKIP_POST_DEPLOY_CHECK` and `--skip-post-check`** — the operator explicitly invoked the command, so both opt-outs are bypassed; only `claude not on PATH` will skip.

## Tests

- **Unit tests follow the `services/` conventions** (`services.instructions.md`, "Test File Convention"): colocated with the code (`core/sync.py` → `core/test_sync.py`; the package's own `__init__.py` → `test_cli.py`), `unittest.mock` scoped to the test. `cli` is in pytest's `testpaths`, so `make test` runs them.
- **Three test files test files of the repository, not a CLI module**: `test_caddy_config.py` (the Caddy files), `test_container_images.py` (every image names a digest, and Dependabot reads every Dockerfile) and `test_container_logs.py` (every service limits its log). They are here because they need the standard library only.
- **`test_webhook.py` is the `test-webhook` command, not a test.** `cli/conftest.py` keeps pytest from importing it (`collect_ignore`). Do not name a new command module `test_*.py`: pytest would import it as a test module.

## Build & Deploy commands

```bash
make deploy    # Standalone: Terraform | Shared: rsync + compose (reads .env.droplet)
make sync      # Push .env + .env.relays to droplet + restart services
make sync LOCAL_FILES=1  # rsync files + rebuild + restart + claude sanity check
make sync SKIP_POST_CHECK=1  # skip the post-deploy claude sanity check
make destroy   # Terraform destroy
make pause     # Snapshot + delete droplet (save costs)
make resume    # Restore from snapshot, push .env + .env.relays, start the services like deploy/sync
make sanity-check-deployment  # Run the claude sanity check against the droplet
make poll      # Trigger immediate poll (RELAY=ibkr, IDX=1)
make encryption-key     # Create the console's encryption key [CHANGE=1 | FINISH=1] [ENV=local]
make watermark-reset    # Reset timestamp watermark [RELAY=ibkr or empty] [ENV=local]
make ibkr-flex-dump     # Dump live IBKR Flex XML to services/relays/ibkr/fixtures/raw.xml
make ibkr-flex-refresh  # Fetch live Flex, sanitize, write fixture
make e2e       # Run E2E tests (starts/stops stack)
make lint      # Run ruff linter (FIX=1 to auto-fix) + Prettier (rewrites files) and ESLint on the web console and the user code sandbox + Prettier on the Markdown files
make dev            # Local dev session: stack + backend restart on change + console UI
make console-dev    # Web console dev server alone on :5173 [API=http://localhost:15011]
make console-build  # Build the web console bundle into services/console_ui/dist/
```

Direct CLI:

```bash
python3 -m cli deploy
python3 -m cli sync --local-files
python3 -m cli poll ibkr 1
python3 -m cli watermark-reset --relay ibkr
```

## Docker

- **`env_file:` is the correct pattern for the `relays` service.** Base `docker-compose.yml` declares `env_file: [.env, path: .env.relays, required: false]`. Injects all app-level + relay-specific vars without enumerating each one. Only guards (`API_TOKEN: ${API_TOKEN:?...}`) and vars with compose-level defaults (`POLL_INTERVAL: ${POLL_INTERVAL:-600}`) appear in `environment:`.
- **Every command that starts services on the droplet names its compose files (MANDATORY)**, `-f docker-compose.yml` even when there is no overlay. Left out, Compose takes them from a `COMPOSE_FILE` line of the droplet's `.env`, which could start the relay with `docker-compose.local.yml`. `cli/core/test_compose_files.py` checks `sync`, both deploys, `resume` and `compose_invocation()`; add a new such command there.
- **Test isolation uses `env_file: !override`.** `docker-compose.test.yml` overrides with `env_file: !override` followed by `- .env.test`, replacing rather than appending.
- **A deploy refuses a token or a debug inbox path that could be guessed**, with the web console on or off: `check_droplet_secrets_are_long_enough()` in `_pre_sync_hook` stops `make sync` and `make deploy` when `API_TOKEN`, `MD_API_TOKEN` or `DEBUG_WEBHOOK_PATH` is set and under 32 characters. Anyone can try values against the droplet and nothing slows them down, and the path is the only protection of the debug inbox. The message gives neither the value nor its length, only the minimum. The local and E2E stacks are not checked: they listen on this machine only. A new secret that a public route compares belongs in `_DROPLET_SECRETS`.
- **Pre-deploy validation follows `WEB_CONSOLE_ENABLED`**, on `make sync` and `make deploy`. `_pre_sync_hook` in `cli/__init__.py` validates the env notifier vars only when the web console is off. When it is on, notifiers live in the console db, so the hook validates the admin's login, `CONSOLE_USER` and `CONSOLE_PASSWORD` (the relay refuses to boot with an invalid one), and skips `validate_notifier_env()`. It still dry-runs the relay's first-boot import (`records_from_env`, which writes nothing) and returns a **warning, never an error**, when that import would fail (`pre_sync_hook` returns warnings; `cli.core.pre_sync_checks` prints them after all other output, failure included): the relay will not start on a first boot with a bad env config, but the CLI cannot tell whether the remote console db is already seeded (env notifier vars are then ignored).
- **`DEBUG_WEBHOOK_PATH`** enables the `debug` container. When set in `.env`, the compose default `${DEBUG_REPLICAS:-0}` is overridden to `1` by the CLI's `_compose_env()`.
- **`.dockerignore` uses an allowlist** (`*` then `!services/<module>/**` for each module). New source files within an existing module require **no** `.dockerignore` changes.
- **When adding a new standalone module** (`services/foo/`), add `!services/foo/**` plus test/pycache exclusions to `.dockerignore`, and add the corresponding `COPY` to the Dockerfile. Without this the build context excludes the module.
- **`services/console_ui/` is allowlisted narrowly**: only `Caddyfile` and `dist/**`. Its source and `node_modules` must stay out of the build context. `services/user_code_sandbox/` too: its `src/`, its package files and `.npmrc`, never `node_modules`.
