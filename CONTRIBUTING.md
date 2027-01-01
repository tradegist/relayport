# Contributing to RelayPort

Developer and contributor reference — architecture, setup, testing, project structure, type regeneration, and broker-adapter internals.

For deployment and user-facing documentation, see the [README](README.md).

## Table of Contents

- [Architecture](#architecture)
  - [User code sandbox](#user-code-sandbox)
  - [Trade queue](#trade-queue)
- [Commands](#commands)
- [Testing](#testing)
- [Debug Webhook Inbox](#debug-webhook-inbox)
- [IBKR Fixtures](#ibkr-fixtures)
- [TypeScript Types](#typescript-types)
- [Python Types](#python-types)
- [Project Structure](#project-structure)
- [Flex XML Parsing](#flex-xml-parsing)
- [IBKR ID Reference](#ibkr-id-reference)

## Architecture

RelayPort watches broker accounts and tells other systems about each trade. It runs as a few Docker containers on one small server, started by a single Compose file.

```
 Brokers                        relays container                       Receivers
┌─────────┐   poll (reports)   ┌───────────────────────────────┐      ┌──────────┐
│  IBKR   │ ─────────────────► │ adapter: broker format → fill │      │ your     │
│  Kraken │ ─────────────────► │ engine:  skip what was sent,  │ ───► │ webhooks │
└─────────┘  listen (live)     │          group into trades    │      └──────────┘
                               │ notifier: send, then mark     │
                               └───────────────────────────────┘
```

| Container           | Role                                                        | Runs                                                                 |
| ------------------- | ----------------------------------------------------------- | -------------------------------------------------------------------- |
| `caddy`             | HTTPS and routing. The only one reachable from the internet | On the droplet, unless another project's Caddy is used (shared mode) |
| `relays`            | Everything above, the HTTP API and the web console's API    | Always                                                               |
| `market_data`       | A separate API for dividend dates                           | Always                                                               |
| `console`           | The web console's pages (static files)                      | When `WEB_CONSOLE_ENABLED=true`                                      |
| `user_code_sandbox` | Runs the JavaScript that users write                        | When the console is on and a Google OAuth client is set              |
| `debug`             | Keeps webhooks so that you can look at them                 | When `DEBUG_WEBHOOK_PATH` is set                                     |

Five ideas explain most of the code:

- **Google is outside the core.** It lives in `services/integrations/google/` and imports the core, never the other way round: `main.py` builds it and passes it in.
- **Adapters are thin, engines are shared.** A broker adapter (`services/relays/<broker>/`) only fetches and translates. Polling, listening, deduplication, grouping and sending are the same for every broker (`services/relay_core/`).
- **Mark after notify.** A fill is marked as sent only after a notifier delivered it, or after its retry was saved. A crash can send a trade twice, but never lose one. Receivers drop duplicates by `deliveryId`.
- **A slow destination gets a queue.** A notifier whose destination is slow, or adds a row each time (today: the Google Sheet notifier), is not sent trades while the relay polls or listens. `notify()` stores them in the deliveries db, which counts as delivered, and the trade queue (`relay_core/deliveries/trade_queue/`) writes them afterwards: four threads, one part of 25 trades at a time per user, users taking turns. A second thread deletes trades whose time is up, every minute. See [Trade queue](#trade-queue).
- **What belongs to a user stays with that user.** With the web console on, notifiers, deliveries and sessions have an owner, stored secrets are encrypted, and code that users write is locked in a container of its own.

How each package works is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### User code sandbox

The Google Sheet notifier lets users write a little JavaScript that turns a trade into the row of a sheet. It runs for every delivery, and the console's API can run it on their latest trades, as a preview:

```js
const { trade } = $context;
return [trade.symbol, trade.volume, trade.price];
```

That code comes from people we do not know, so it is treated as hostile. It runs in `services/user_code_sandbox/` and nowhere else, inside three layers:

```
┌─ relays container ─────────────────┐
│  run_user_code(code, trades)       │  has the secrets and the network
│  checks every reply as hostile     │
└───────────────┬────────▲───────────┘
        request │        │ reply          Unix socket, one line
                ▼        │                each way
┌─ LAYER 1: user_code_sandbox container ─────────────────────┐
│  no network · no secrets · read-only disk · little memory  │
│                                                            │
│  Supervisor (never runs users' code)                       │
│   └─ queue: one run at a time, deliveries before previews  │
│                │ starts one process per run,               │
│                ▼ each as a system user of its own          │
│  ┌─ LAYER 2: Node process ──────────────────────────────┐  │
│  │  no privileges · empty environment · killed at 10 s  │  │
│  │                                                      │  │
│  │  ┌─ LAYER 3: QuickJS engine, new for each trade ──┐  │  │
│  │  │  16 MB of memory · 300 ms                      │  │  │
│  │  │                                                │  │  │
│  │  │  the user's code:                              │  │  │
│  │  │  const { trade } = $context;                   │  │  │
│  │  │  return [trade.symbol]  ──►  ["AAPL"]          │  │  │
│  │  └────────────────────────────────────────────────┘  │  │
│  └──────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────┘
```

| Layer          | What it is                                          | What it is for                                                                                                           |
| -------------- | --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| Container      | An isolated Linux environment                       | If all else fails, there is no secret to steal and no network to send it over                                            |
| Node process   | A temporary process that serves one request         | Can be killed from outside: the engine's own time limit is not exact. Its system user keeps it away from every other run |
| QuickJS engine | A small JavaScript interpreter, inside that process | Has plain JavaScript and `$context`, which holds the trade. No files, network or timers                                  |

**The path of a request:**

1. The relay sends the code and up to 25 trades. More would not fit in the 10 s of a run if each took its full 300 ms.
2. The supervisor queues the request. It reads only whether it is a delivery or a preview: the rest could be large or hostile, and a crash there would stop everyone's runs. When its turn comes, it starts a process with a system user that no other run has.
3. For each trade, that process makes a new engine and runs the code in it. A script of ours inside the engine checks the row and turns it into plain text. Reading a hostile value from outside could run more of the user's code.
4. The process checks that text again, and sends the reply.
5. The relay checks the reply once more, as if the user had written it.
6. The supervisor kills whatever is left of that system user, and only then starts the next run.

**One user's trades never reach another user.** A process is given the trades of one user only. Even code that broke out of the engine could not read another run, the requests that wait in the supervisor, or the socket: Linux refuses it, because they belong to other system users. It would take a serious hole in the engine and a second one, in Linux itself or in the supervisor.

**The sandbox checks this on every start.** Containers use the kernel of the machine they run on, so tests on another machine do not prove it for the droplet. The supervisor starts two harmless processes as different users, and one tries to reach the other, the supervisor and the socket. If Linux allows any of it, the supervisor writes what to the log and exits, and no user's code runs.

**Every protection has a test that fails without it.** `make user-code-sandbox-attack` sends hostile code to the real container. When you change a protection, remove it once and check that a test fails. The rules are in [services/user_code_sandbox/CLAUDE.md](services/user_code_sandbox/CLAUDE.md).

### Trade queue

A webhook receives a payload while the relay polls or listens. A destination that is slow, or that adds a row each time it is sent a trade, cannot be served that way: a write of a minute would hold up the relay, and a write that is repeated adds the row twice. A notifier for such a destination is a `QueuedNotifier`; the Google Sheet notifier is the only one. Its trades are stored first and written afterwards, by `services/relay_core/deliveries/trade_queue/`:

```
  broker ──► engine thread (poller or listener)
                  │ a payload of trades
                  ▼
┌─ LAYER 1: notify(), in the engine's thread ────────────────────┐
│ 1. webhooks and other notifiers are sent the payload           │
│ 2. direct send, only with 0 days or a full queue               │
│ 3. one commit: the trades not queued before, encrypted,        │
│    in parts of 25                    fails → nothing is marked │
└────────────────────────────────────────────────────────────────┘
                  │ committed → the engine marks the fills
                  ▼
┌─ LAYER 2: deliveries db (SQLite, one file) ────────────────────┐
│ deliveries              one row per delivery: waiting, counts, │
│                         until when it is kept                  │
│ trade_queue_parts       the trades, encrypted, 25 per row      │
│ trade_queue_seen_trades a hash per trade that was queued       │
│ trade_queue_notifiers   held until when, failures in a row,    │
│                         failing since when                     │
│ trade_queue_direct_sends  direct sends without an answer       │
│ trade_queue_row_counts  rows per user and minute, for the      │
│                         limit of an hour                       │
└────────────────────────────────────────────────────────────────┘
        ▲ │ reads and commits                  ▲ │ reads and commits
        │ ▼                                    │ ▼
┌─ LAYER 3: worker ──────────────┐ ┌─ upkeep ────────────────────┐
│ 4 threads of its own           │ │ 1 thread, every minute      │
│ 1 part at a time per user      │ │ deletes trades out of time  │
│ user served longest ago first  │ │ emails the owner, the host  │
└────────────────────────────────┘ └─────────────────────────────┘
        │ prepare_part        │ write_part
        │                     └──────────────────────┐
        ▼                                            ▼
┌─ user code sandbox ────────────┐ ┌─ destination ───────────────┐
│ runs the user's code,          │ │ one request per part        │
│ one user after the other       │ │ (a Google Sheet)            │
└────────────────────────────────┘ └─────────────────────────────┘
```

| Layer         | Where it runs                                 | What it is for                                                                                                                     |
| ------------- | --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `notify()`    | The thread that polls or listens              | Never waits for the slow destination. Once the trades are committed, the relay owes nothing to the broker's feed                   |
| Deliveries db | SQLite, on the `relay-config` volume          | The only thing the layers share. Every step that matters is one commit in it, so a crash leaves a state the next start understands |
| Worker        | Four threads of its own, not those of the API | Writes the trades. One user with a backlog, slow code or a slow destination holds up one thread for one part                       |
| Upkeep        | One thread of its own                         | Deletes a trade when its time is up, whatever the worker is doing, and sends the emails                                            |

A fourth part works next to these. Every minute, a job on the event loop (`failing_notifiers/pause_job.py`) looks for notifiers that wrote no trade for 7 days, or for as long as they keep unsent trades. It warns their owner a day before, then pauses them. A pause changes the console db and the running relays, so it takes the same lock as a change made in the web console, and the worker's threads never make one.

**The path of a part**, from the queue to the destination:

```
  worker thread            deliveries db          sandbox      destination
       │                         │                   │              │
       │  1. who is due?         │                   │              │
       ├────────────────────────►│                   │              │
       │  2. read the notifier (console db) and the first part      │
       ├────────────────────────►│                   │              │
       │  3. take a write and the rows within the limits             │
       ├────────────────────────►│                   │              │
       │  4. prepare_part: build the rows            │              │
       ├────────────────────────────────────────────►│              │
       │  5. begin_send: "about to send", committed  │              │
       ├────────────────────────►│                   │              │
       │  6. write_part: one request                 │              │
       ├───────────────────────────────────────────────────────────►│
       │  7. delete the part and count its trades, in one commit    │
       ├────────────────────────►│                   │              │
       │  8. release the user: the next one has its turn            │
```

1. A thread claims a user who has something due and whom no other thread serves. Of those, the user served longest ago.
2. The notifier is read as it is stored now, so a correction, a pause or a deletion applies to the next part.
3. The limits are checked: `take_write_place` asks for the right to make one write (for a Google Sheet, `integrations/google/request_limits.py`), and the part's trades are added to the user's rows of the hour. Over a limit, the whole notifier is held back until there is room. It is not a failure, and nothing was run or asked for it. The check never waits, so it holds no thread.
4. `prepare_part` runs the user's code. For a Google Sheet it also gets the access token, checks the file and takes the file's turn (one write at a time per file). Nothing has left the relay yet, so this step can be repeated any number of times.
5. `begin_send` commits that the part is about to be sent. It succeeds only if the delivery still waits and its time is not up, which is what keeps expiry, a deletion and a second sender out.
6. `write_part` makes the one request to the destination.
7. The part is deleted and its trades are counted in one commit: a trade is deleted as soon as it is written.
8. `release_part` gives back what step 4 took, the place of the write ends, rows that were not written are given back, and the user is released. A failure is recorded instead of step 7, and the part is tried again after 1, 5 and 15 minutes, 1 hour, then every 6 hours. After a send without an answer the wait is at least 15 minutes, then 1 hour.

**What a crash can do.** Before step 5 and after step 7, no trade is lost or written twice: the part is still there, or it is gone. (Rows that were counted stay counted for an hour.) Between 5 and 7 nobody can know whether the destination wrote the part, so it is sent again, and after three sends in a row without an answer it is given up and recorded as not delivered. That is the one place where a trade can be written twice, three times at most.

**A trade is queued once.** The poller and the listener can both send the same trade, in payloads that hold different trades. So the queue remembers each trade by a hash of the identifiers its broker gave it, and the check is in the same transaction as the commit.

**Every protection has a test that fails without it**, as for the sandbox. The crash tests (`test_crashes.py`) run each step in a process that kills itself, then start again. The rules, with the full table of what `notify()` does in each case, are in [services/relay_core/CLAUDE.md](services/relay_core/CLAUDE.md) ("The trade queue").

## Commands

All operations are available via `make` or the Python CLI directly. Run `make help` to see the full list:

```
  make deploy            Deploy infrastructure (Terraform + Docker)
  make destroy           Permanently destroy all infrastructure
  make pause             Snapshot droplet + delete (save costs)
  make resume            Restore droplet from snapshot
  make setup             Create .venv and install all dependencies
  make sync              Push .env + .env.relays + restart (S=service B=1 LOCAL_FILES=1 ENV=local)
  make poll              Trigger an immediate poll (RELAY=ibkr IDX=1 V=1 REPLAY=N)
  make encryption-key    Create the key that encrypts the web console's stored secrets [CHANGE=1 | FINISH=1] [ENV=local]
  make fake-fill         Send a made-up fill, or COUNT of them, to a relay's notifiers, at their real destinations unless DEBUG_WEBHOOK_PATH is set (local stack unless ENV=prod, which needs that variable)
  make fake-failing-days Have the failing notifiers of a relay look as if they had failed for DAYS more days, to see the warning and the pause (local stack only) [DAYS=6 RELAY=ibkr]
  make watermark-reset   Reset the timestamp from which fills are polled [RELAY=ibkr] [ENV=local]
  make sanity-check-deployment  Check the droplet's containers and logs with the claude CLI
  make reset-db          Drop dedup and metadata tables (fresh state) [ENV=local Y=1]
  make ibkr-flex-dump    Download and print the current IBKR Flex report
  make ibkr-flex-refresh Request a fresh IBKR Flex report, then download it
  make test-webhook      Send sample trades to webhook endpoint
  make types             Regenerate TypeScript + Python types from Pydantic models
  make test              Run unit tests (pytest, the web console's Vitest, the user code sandbox's node:test)
  make typecheck         Run mypy strict type checking (+ tsc)
  make lint              Run ruff linter (FIX=1 to auto-fix) + Prettier and ESLint on the web console and the user code sandbox + Prettier on the Markdown files
  make console-dev       Web console dev server with hot reload (API=http://localhost:15011)
  make console-build     Build the web console bundle into services/console_ui/dist/
  make e2e               Run E2E tests (starts/stops stack automatically)
  make e2e-up            Start E2E test stack (relays + debug + user code sandbox)
  make e2e-run           Run E2E tests (stack must be up)
  make e2e-down          Stop and remove E2E test stack
  make user-code-sandbox-attack  Attack the real user code sandbox container (part of make e2e-run)
  make dev               Local dev: stack + backend restart on change + console UI with hot reload
  make local-up          Start full stack locally (no TLS, direct port access)
  make local-down        Stop local stack
  make logs              Stream logs (S=service ENV=local, default: relays on droplet)
  make stats             Show container resource usage
  make ssh               SSH into the droplet
  make help              Show available commands
```

Most targets map 1:1 to `python3 -m cli <command>` — useful on Windows where `make` isn't available. Exceptions: `ibkr-flex-dump` and `ibkr-flex-refresh` invoke `python -m relays.ibkr.flex_dump` directly and have no `cli` equivalent.

> [!NOTE]
> `make sync LOCAL_FILES=1` requires `rsync` and SSH, which are only native on macOS and Linux. On Windows, use [WSL](https://learn.microsoft.com/en-us/windows/wsl/).

Usage examples showing the parameter variants:

```bash
make sync                                      # push .env + .env.relays + restart all services
make sync S=relays                             # push env + restart one service
make sync B=1                                  # push env + rebuild images + restart
make sync LOCAL_FILES=1                        # rsync files + rebuild + restart (full deploy)
make sync LOCAL_FILES=1 S=relays               # full deploy, rebuild only relays
make poll                                      # trigger immediate Flex poll (IBKR, primary)
make poll RELAY=ibkr IDX=2                     # trigger second account poller
make poll V=1                                  # verbose (stream container logs)
make poll REPLAY=3                             # resend 3 trades (skip dedup)
make reset-db ENV=local                        # drop dedup + meta tables on local stack (prompts)
make reset-db ENV=local Y=1                    # same, no prompt
make reset-db                                  # reset on prod droplet (prompts)
make test-webhook                              # send 3 sample trades to webhook
make test-webhook S=2                          # send to second webhook
make logs                                      # stream relays logs (droplet)
make logs S=debug                              # stream debug inbox logs
make logs ENV=local                            # stream local stack logs
```

### Which service to sync

After changing a variable in `.env` or `.env.relays`, restart only the affected service:

| Variable                                        | Service | Command              |
| ----------------------------------------------- | ------- | -------------------- |
| `API_TOKEN`, relay vars, webhook vars, `RELAYS` | relays  | `make sync S=relays` |
| `SITE_DOMAIN`                                   | caddy   | `make sync S=caddy`  |
| Multiple services or unsure                     | all     | `make sync`          |

### Syncing code changes

#### Local stack

When `DEFAULT_CLI_ENV=local` (or `ENV=local`), `make sync` simply restarts all containers. Bind mounts in `docker-compose.local.yml` ensure your code changes are picked up automatically — no rebuild needed:

```bash
make sync              # restart containers (when DEFAULT_CLI_ENV=local)
make sync ENV=local    # explicit override
```

#### Remote droplet

`make sync` only pushes `.env` + `.env.relays` and restarts containers — it does **not** update source files on the droplet. When you change Python code, Dockerfiles, or Compose config, use `LOCAL_FILES=1` to sync everything:

```bash
make sync LOCAL_FILES=1
```

This runs a full pre-deploy pipeline before anything reaches the droplet:

1. Verify you're on `main` (aborts on feature branches)
2. Verify working tree is clean (aborts on uncommitted changes)
3. `make typecheck` — mypy strict type checking (and `tsc`)
4. `make lint` — ruff, plus Prettier and ESLint on the web console and the user code sandbox, and Prettier on the Markdown files. Prettier rewrites files, so the working tree is checked again after this step (aborts and names the changed files: commit them first)
5. `make test` — all unit tests
6. `make e2e` — E2E tests (skip with `SKIP_E2E=1`)
7. Build the web console bundle (`npm ci` + `npm run build` in `services/console_ui/`)
8. `rsync` project files to the droplet (respects `.gitignore`, excludes `.env`, `.env.relays`, `.env.droplet`), then the built bundle
9. Push `.env` + `.env.relays`
10. `docker compose up -d --build --force-recreate`

If any step fails, the deploy aborts — nothing reaches the droplet.

If you forked this repo, pull upstream changes first, then deploy:

```bash
git pull upstream main   # merge latest changes from upstream
make sync LOCAL_FILES=1  # deploy to your droplet
```

## Testing

```bash
make test        # all unit tests: pytest, the web console's Vitest, the user code sandbox's node:test
make typecheck   # strict mypy checking, plus tsc
make lint        # run ruff, plus Prettier and ESLint on the web console and the user code sandbox, and Prettier on the Markdown files
```

`make lint` **formats** the web console (`services/console_ui/`) and the user code sandbox (`services/user_code_sandbox/`) with Prettier before linting it, and every Markdown file of the repo (`make markdown-format`, with the settings in the root `.prettierrc`, which an editor that formats on save applies too) — it rewrites files, so run it before you commit. CI runs lint, typecheck and tests and then fails if any tracked file changed, so a pull request with unformatted code cannot pass. A second CI job runs `make user-code-sandbox-attack`, also once a week, because a new version of the base image can come out while nothing changes here; the rest of the E2E tests run only on your machine.

Node.js 24.12 or later is needed for the web console and the user code sandbox. Their packages are installed on first use.

### E2E tests

E2E tests run against a local Docker stack (`docker-compose.test.yml`) with the relays, debug webhook and user code sandbox services.

```bash
make e2e          # start stack → run tests → stop stack
make e2e-up       # start test stack (idempotent)
make e2e-run      # run E2E tests (stack must be up)
make e2e-down     # stop and remove test stack
```

- Credentials live in `.env.test` (gitignored). Template: `env_examples/env.test`.
- `make e2e-run` restarts the `relays`, `debug` and `user_code_sandbox` containers to pick up code changes from volume mounts, then runs the E2E tests. Safe to call repeatedly — no rebuild needed.
- Test relays service runs on `localhost:15011` with token `test-token`.

#### Listener E2E tests

Listener E2E tests are **opt-in** — they require a running [ibkr_bridge](https://github.com/tradegist/ibkr_bridge) local stack and additional `.env.test` variables:

```env
LISTENER_ENABLED=true
IBKR_BRIDGE_WS_URL=ws://host.docker.internal:15101/ibkr/ws/events
IBKR_BRIDGE_API_BASE_URL=http://localhost:15101
IBKR_BRIDGE_API_TOKEN=<matching bridge's API_TOKEN>
```

Tests skip (not fail) when `LISTENER_ENABLED` is unset, bridge credentials are missing, or the bridge is unreachable. The fill test requires US market hours — it places a MKT order and `pytest.skip()`s if no fill arrives within 10 seconds.

### Local production stack

Run the full production stack on your local machine — no TLS, no Caddy, direct port access:

```bash
make local-up     # build and start all services
make local-down   # stop and remove containers
```

Endpoints after startup:

| Service     | URL                                                                            |
| ----------- | ------------------------------------------------------------------------------ |
| Relays      | http://localhost:15001/health                                                  |
| Market data | http://localhost:15002 (Bearer token `MD_API_TOKEN`)                           |
| Debug       | http://localhost:15003/debug/webhook/{path} (when `DEBUG_WEBHOOK_PATH` is set) |

These ports listen on `127.0.0.1` only: another device on your network cannot open them. The `.env.local` template is committed, so its tokens and password are public.

#### Updating the local stack after code changes

`docker-compose.local.yml` adds read-only bind mounts that shadow the baked-in image files with your local source tree. This means **code changes are visible on container restart — no rebuild needed**:

```bash
make sync                    # restart all containers (when DEFAULT_CLI_ENV=local)
make sync ENV=local          # explicit: restart local stack
```

`make local-up` is only needed for the initial build or after changing `requirements.txt` / Dockerfile.

#### Dev session with automatic restarts

```bash
make dev   # local stack + backend restart on change + web console UI with hot reload
```

One terminal, three things: the local stack above, `docker compose watch` restarting a service a few seconds after one of its Python files changes (the `develop.watch` rules in `docker-compose.local.yml`; test files are ignored), and the web console's Vite dev server on http://localhost:5173/console/. Ctrl-C stops all three — the stack stays up only if it was already running. Server output: `make logs ENV=local`.

#### Local settings: `.env.local`

The local stack, and commands such as `make poll ENV=local`, read `.env.local` (gitignored, never pushed to the droplet) and no other env file: nothing in your `.env` or `.env.relays` reaches them. `make dev`, `make local-up` and `make setup` create it from `env_examples/env.local`, which turns the web console on and reaches nothing outside your machine: no relay is connected (`RELAYS=`, so no broker account is polled), no notifier is defined, and alert emails are off. The notifiers you add in the console send to their real destinations, made-up fills (`make fake-fill`) included.

If your file lacks a variable the stack cannot start without, the command stops, names it and prints the line to add. To use a real account locally, copy its variables from `.env.relays` into `.env.local` and name the relay in `RELAYS`. Its real trades then go to the destinations of your local notifiers: uncomment `DEBUG_WEBHOOK_PATH` to send everything to the local debug inbox instead. Remove `FAKE_FILL_RELAYS` when you connect the relay it names; otherwise the `relays` container exits at startup. Data (console notifiers, dedup, watermarks) lives in Docker volumes and survives `make local-down`.

## Debug Webhook Inbox

The `debug` service is a lightweight HTTP inbox that captures webhook payloads for inspection. It is disabled by default, on the local stack too, and enabled by setting `DEBUG_WEBHOOK_PATH`.

### Enabling

Add to `.env` (droplet) or `.env.local` (local stack):

```env
DEBUG_WEBHOOK_PATH=my-secret-path
```

Then restart the stack:

```bash
make sync ENV=local    # local stack
make sync              # production droplet
```

The container only starts when `DEBUG_WEBHOOK_PATH` is non-empty. When the webhook notifier has `DEBUG_WEBHOOK_PATH` set, it automatically routes to `http://debug:9000/debug/webhook/{path}` instead of the production `TARGET_WEBHOOK_URL`.

### API

All endpoints are at `/debug/webhook/{path}` where `{path}` must match `DEBUG_WEBHOOK_PATH`. Requests to any other path return 404. **There is no auth header** — the path segment itself acts as the shared secret.

| Method   | Endpoint                | Description                            |
| -------- | ----------------------- | -------------------------------------- |
| `POST`   | `/debug/webhook/{path}` | Capture a payload (called by notifier) |
| `GET`    | `/debug/webhook/{path}` | Return all stored payloads             |
| `DELETE` | `/debug/webhook/{path}` | Clear the inbox                        |

### Viewing and clearing payloads

**Local stack (port 15003):**

```bash
# Fetch all stored payloads
curl http://localhost:15003/debug/webhook/my-secret-path

# Clear the inbox
curl -X DELETE http://localhost:15003/debug/webhook/my-secret-path
```

**Production (via Caddy):**

```bash
curl https://trade.example.com/debug/webhook/my-secret-path
curl -X DELETE https://trade.example.com/debug/webhook/my-secret-path
```

The `GET` response shape:

```json
{
  "count": 1,
  "payloads": [
    {
      "received_at": "2025-01-01T12:00:00+00:00",
      "headers": { "Content-Type": "application/json", "X-Signature-256": "sha256=..." },
      "payload": { "event": "trades", "trades": [ ... ] }
    }
  ]
}
```

### Inbox capacity

Payloads are stored **in memory only** — they are lost on container restart. The inbox holds up to `MAX_DEBUG_WEBHOOK_PAYLOADS` entries (default 100, hard max 150). When full, the oldest entry is evicted on each new `POST`.

### Verbose logging

Set `DEBUG_LOG_LEVEL=DEBUG` in `.env` to include full payloads and headers in container logs:

```bash
make logs S=debug ENV=local    # local stack
make logs S=debug              # production droplet
```

At `INFO` level only a summary line is logged (`Captured webhook payload (N/100 stored)`). At `DEBUG` level the full payload and headers are included.

## IBKR Fixtures

Sanitized Flex XML responses live in `services/relays/ibkr/fixtures/`:

- `activity_flex_sample.xml` — Activity Flex (`<Trade>` rows)
- `trade_confirm_sample.xml` — Trade Confirmation (`<TradeConfirm>` rows)

The `TestLiveFixtures` tests in `services/relays/ibkr/test_flex_parser.py` parse these at CI time, so they double as a **schema-drift alarm**: if IBKR renames or removes an attribute the parser depends on, the next fixture refresh fails these tests instead of silently shipping a regression.

### Refreshing a fixture

Requires `IBKR_FLEX_TOKEN` and `IBKR_FLEX_QUERY_ID` (or `_2` suffix variants) in `.env.relays`.

```bash
make ibkr-flex-refresh          # primary query (IBKR_FLEX_QUERY_ID)
make ibkr-flex-refresh S=_2     # secondary query (IBKR_FLEX_QUERY_ID_2)
```

The target:

1. Fetches a live response into `services/relays/ibkr/fixtures/raw.xml`
2. Detects the response type by grepping for `<TradeConfirm` in the XML
3. Runs `sanitize.py` to produce either `activity_flex_sample.xml` or `trade_confirm_sample.xml`
4. Deletes `raw.xml`

If fetch or sanitize fails, `raw.xml` is left in place for inspection — the `&&` chaining in the recipe prevents partial cleanup.

### Just dumping (no sanitize)

```bash
make ibkr-flex-dump F=/tmp/raw.xml       # primary query → file
make ibkr-flex-dump S=_2 F=/tmp/raw2.xml # secondary query → file
make ibkr-flex-dump                      # writes to services/relays/ibkr/fixtures/raw.xml
```

Useful for inspecting a response without overwriting the committed fixture.

### Sanitizer rules

`services/relays/ibkr/fixtures/sanitize.py` is regex-based on `attr="value"` pairs, so it preserves the source document's attribute order and whitespace byte-for-byte apart from the redacted values — ideal for reviewing diffs on refresh. Two classes of replacement:

- **Static attrs** (`accountId`, `acctAlias`, `model`, `traderID`, origin/related IDs) — single constant across every row (account-level facts don't vary per fill).
- **Per-row attrs** (`tradeID`, `ibExecID`/`execID`, `ibOrderID`/`orderID`, `transactionID`, `brokerageOrderID`, `exchOrderId`, `extExecID`) — a 1-indexed counter substituted into a template. First row gets `{n}=1`, second `{n}=2`, etc. Without this the parser's execId-based dedup would collapse multi-row dumps into a single fill.

The sanitizer caps each fixture at `_MAX_ROWS = 3`. Live Flex responses can contain dozens of rows; a fixture only needs a handful for schema-drift detection.

**Idempotent** — re-running `sanitize.py` on an already-sanitized file produces byte-identical output. Safe to run `make ibkr-flex-refresh` repeatedly.

### Safety: raw dumps are gitignored

`.gitignore` ignores `services/relays/ibkr/fixtures/raw*.xml` — raw responses contain real execution IDs (paper or live) and must never be committed. Stick to the `raw*.xml` pattern when dumping manually, or use `make ibkr-flex-refresh` which cleans up after itself.

### When to refresh

- **After noticing unknown attributes in logs.** The parser forwards unknown attrs into `Fill.raw` silently; a fixture refresh is how you'd notice IBKR added new ones.
- **Quarterly.** IBKR adds attributes occasionally. A scheduled refresh catches drift before a real edge case does.
- **After changing the parser.** Edits to `flex_parser.py`'s alias map or `_FILL_TAGS` — re-running the fixture tests verifies nothing regressed.

The committed fixture diff on refresh is itself a useful "what changed at IBKR" log — a refresh with no diff means the schema is stable.

## TypeScript Types

Webhook payload types are available as a TypeScript package under `types/typescript/`:

```
types/typescript/
  index.d.ts                 # Barrel: exports BrokerRelay, RelayApi, MarketDataApi, ConsoleApi namespaces
  package.json               # @tradegist/relayport-types
  shared/
    index.d.ts               # Re-exports: BuySell, Fill, Trade
    types.d.ts               # Generated from services/shared/models.py (via schema_gen.py)
    types.schema.json         # Intermediate JSON Schema
  relay_api/
    index.d.ts               # Re-exports: WebhookPayloadTrades, WebhookPayload, RunPollResponse, HealthResponse
    types.d.ts               # Generated from services/relay_core/relay_models.py (via schema_gen.py)
    types.schema.json         # Intermediate JSON Schema
  market_data_api/           # Same files: requests and responses of the dividend API
  console_api/               # Same files: the web console's API (TypeScript only)
```

Usage:

```typescript
import { BrokerRelay, RelayApi } from "@tradegist/relayport-types";

const payload: RelayApi.WebhookPayload = ...;    // discriminated union (use this for consumers)
const fill: BrokerRelay.Fill = ...;              // CommonFill primitive
const poll: RelayApi.RunPollResponse = ...;      // relay API types
```

Types are auto-generated from the Pydantic models via `make types`. The `Trade` type follows the CommonFill contract (`orderId`, `symbol`, `side`, `volume`, `price`, `fee`, `cost`, `orderType`, `timestamp`, `source`, `raw`, `fillCount`, `execIds`). The package is not yet published to npm — the API is still evolving.

## Python Types

Pydantic models are also available as a standalone Python package under `types/python/`:

```
types/python/
  pyproject.toml              # relayport-types, deps: pydantic
  relayport_types/
    __init__.py               # Re-exports all public types
    shared.py                 # CommonFill primitives (generated from services/shared/models.py)
    relay_api.py              # Relay API types (generated from services/relay_core/relay_models.py)
    market_data_api.py        # Dividend API types (generated from services/market_data/models/dividends.py)
    notifier/
      __init__.py
      models.py               # Payload contracts (generated from relay_core/notifier/models.py)
```

Usage:

```python
from relayport_types import Fill, Trade, BuySell                      # CommonFill primitives
from relayport_types import WebhookPayload, WebhookPayloadTrades       # notifier contracts
from relayport_types.notifier.models import WebhookPayloadTrades       # direct path
```

Auto-generated by `gen_python_types.py` — each source file is copied verbatim with one import-depth rewrite. Run `make types` to regenerate. Do not edit the generated files manually.

## Project Structure

The directories and what they are for. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) goes down to the files.

```
├── Makefile                       # Shortcuts for everything (make help)
├── cli/                           # Operator commands: deploy, sync, poll, … (Python, stdlib only)
│   └── core/                      # The part shared with the sibling project ibkr_bridge
├── env_examples/                  # Templates of the env files (make setup copies them)
├── docker-compose.yml             # All services
├── docker-compose.local.yml       # Local stack: direct ports, no TLS, your source mounted
├── docker-compose.test.yml        # E2E test stack
├── docker-compose.shared*.yml     # Droplet shared with another project's Caddy and network
├── terraform/                     # The droplet, its firewall and its address
├── infra/caddy/                   # Reverse proxy: one file per routed service in sites/
├── services/
│   ├── relay_core/                # The relays container: what every broker shares
│   │   ├── main.py                # Start: loads the relays, starts engines and HTTP API
│   │   ├── registry.py            # RELAYS → the adapters to load
│   │   ├── poller_engine.py       # Asks a broker for new fills at an interval
│   │   ├── listener_engine.py     # Receives fills live over a WebSocket
│   │   ├── dedup/                 # Which fills were sent already (SQLite)
│   │   ├── notifier/              # Sends trades: what all types share, webhook/ and google_sheet/
│   │   ├── fx/                    # Exchange rates added to trades
│   │   ├── routes/                # HTTP API of the relays
│   │   ├── console/               # HTTP API of the web console: sign-in, sessions, notifiers, preview of sandbox code
│   │   ├── console_db/            # What the console stores: users, sessions, notifiers, Google accounts
│   │   ├── deliveries/            # What was sent to each notifier, the retries, the latest trade per source, and trade_queue/
│   │   ├── encryption/            # Encryption of the stored secrets
│   │   ├── user_code_sandbox/     # Client of the user code sandbox
│   │   └── tests/e2e/             # E2E tests of the relays
│   ├── relays/                    # Broker adapters: ibkr/ and kraken/
│   ├── integrations/              # Other external services: google/ (sign-in, connected accounts, files and sheets, adding rows)
│   ├── shared/                    # Models that all services use: Fill, Trade, … (no container)
│   ├── market_data/               # The dividend API
│   ├── console_ui/                # Web console pages (React, Mantine, Vite)
│   ├── user_code_sandbox/         # Runs users' JavaScript (Node, QuickJS)
│   │   ├── src/                   # supervisor · run (one process) · engine (one per trade)
│   │   └── tests/e2e/             # Attacks on the real container
│   └── debug/                     # Debug webhook inbox
├── scripts/                       # Tools run by hand, not part of the product
├── types/                         # Generated TypeScript and Python types (make types)
├── schema_gen.py, gen_*.py        # Their generators
└── docs/                          # Architecture, plans
```

Unit tests are next to the code they test (`registry.py` → `test_registry.py`, `engine.ts` → `engine.test.ts`). Most directories have a `CLAUDE.md` with the rules for working in them. They are written for AI assistants, and just as useful to people.

## Flex XML Parsing

The relay supports both **Activity Flex Queries** (`<Trade>` tags) and **Trade Confirmation Flex Queries** (`<TradeConfirm>` / `<TradeConfirmation>` tags). To handle both formats in a unified way, the parser makes the following assumptions:

- **Field names are normalized** to a single canonical name when IBKR uses different attribute names across formats:

  | Canonical name       | Activity Flex attribute | Trade Confirmation attribute |
  | -------------------- | ----------------------- | ---------------------------- |
  | `price`              | `tradePrice`            | `price`                      |
  | `commission`         | `ibCommission`          | `commission`                 |
  | `commissionCurrency` | `ibCommissionCurrency`  | `commissionCurrency`         |
  | `orderId`            | `ibOrderID`             | `orderID`                    |
  | `transactionId`      | `transactionID`         | —                            |
  | `ibExecId`           | `ibExecID`              | `execID`                     |
  | `taxes`              | `taxes`                 | `tax`                        |
  | `settleDateTarget`   | `settleDateTarget`      | `settleDate`                 |
  | `tradeMoney`         | `tradeMoney`            | `amount`                     |

- **All known fields are preserved in `raw`** — the full IBKR XML attributes are captured in the `raw` dict on each Fill (and propagated to Trade). CommonFill fields (`execId`, `symbol`, `side`, `volume`, `price`, `fee`, `cost`, `timestamp`, `orderType`, `source`) are extracted as top-level fields. Unknown XML attributes also appear in `raw` but are not reported as errors.

- **Fills are aggregated into trades** by `orderId`. When an order has multiple fills:
  - `volume` is the sum of all fills
  - `price` is the quantity-weighted average (VWAP)
  - Financial fields (`cost`, `fee`) are summed
  - `timestamp` uses the latest value across fills
  - `raw` comes from the first fill
  - `execIds` is an array of execution IDs (one per fill), so you can trace back to individual executions
  - `fillCount` is the number of fills in the group

- **Deduplication** uses `execId` as the primary key. For Flex XML, `execId` is resolved via a fallback chain: `ibExecId` → `transactionId` → `tradeID`. `ibExecId` is preferred because it is the most specific identifier. Processed IDs are stored in a SQLite database (WAL mode).

- **Parse errors never break the runtime.** Malformed rows are skipped and reported in the `errors` array. Bad float values default to `0.0`.

The XML parsing logic lives in [`services/relays/ibkr/flex_parser.py`](services/relays/ibkr/flex_parser.py).

If you notice any mistakes in the webhook payload or field mapping, please [open a PR](../../pulls).

## IBKR ID Reference

IBKR uses different field names for the same identifiers across its APIs. This table maps them:

| Concept                | TWS / ib_async | Flex Activity (AF) | Flex Trade Confirm (TC) | Notes                                                                                                                            |
| ---------------------- | -------------- | ------------------ | ----------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| **Permanent order ID** | `permId`       | `ibOrderID`        | `orderID`               | Account-wide, survives reconnects. The only reliable cross-session order identifier. Exposed as `orderId` in this project's API. |
| Session order ID       | `orderId`      | —                  | —                       | Client-scoped `int`, resets on reconnect. Not used in this project.                                                              |
| Execution / fill ID    | `execId`       | `ibExecID`         | `execID`                | Per-fill unique ID. Format: `hex.hex.seq.seq`. Join key between real-time and Flex at the fill level.                            |
| Transaction ID         | —              | `transactionId`    | —                       | Flex-only monotonic ID. Fallback dedup key when `ibExecId` is absent.                                                            |
| Trade ID               | —              | `tradeID`          | —                       | Flex reporting grouping key. No real-time equivalent.                                                                            |
| Brokerage order ID     | —              | `brokerageOrderID` | —                       | IBKR internal routing ID.                                                                                                        |
| Exchange order ID      | —              | `exchOrderId`      | —                       | ID assigned by the exchange.                                                                                                     |
| External exec ID       | —              | `extExecID`        | —                       | Execution ID from the exchange.                                                                                                  |

**Cross-API join keys:**

- **Order level:** `permId` (TWS) ↔ `ibOrderID` (Flex AF) ↔ `orderID` (Flex TC)
- **Fill level:** `execId` (TWS) ↔ `ibExecID` (Flex AF) ↔ `execID` (Flex TC)

**This project's convention:** The permanent order ID is exposed as `orderId` in `Trade` objects. The execution/fill ID is exposed as `execId` on `Fill` and in the `execIds` array on `Trade`. The dedup key is `execId`, resolved via the fallback chain `ibExecId` → `transactionId` → `tradeID` at parse time.
