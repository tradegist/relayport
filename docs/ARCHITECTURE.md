# RelayPort — Architecture

Descriptive overview of how the system fits together. **Enforceable rules** live in `CLAUDE.md` files (root + per-directory) and their Copilot mirrors. This document is reference material for humans and for Claude when asked architectural questions — it is not auto-loaded into every Claude conversation.

## System overview

Up to six Docker containers in a single Compose stack on a DigitalOcean droplet (debug, console and user code sandbox are optional):

| Service             | Role                                                                                                                                                                                                                                                                               |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `caddy`             | Reverse proxy with automatic HTTPS (Let's Encrypt)                                                                                                                                                                                                                                 |
| `relays`            | Multi-relay service: loads broker adapters via the registry, runs pollers + listeners + HTTP API. Disabled when `RELAYS` is empty (API server still runs for health checks)                                                                                                        |
| `market_data`       | Market data lookup service: REST API for dividend info via Yahoo Finance. Port 8001. Protected by its own `MD_API_TOKEN`                                                                                                                                                           |
| `debug`             | Debug webhook inbox — captures webhook payloads for inspection. Disabled by default (`DEBUG_REPLICAS=0`), enabled when `DEBUG_WEBHOOK_PATH` is set                                                                                                                                 |
| `console`           | Web console UI — a pre-built static bundle behind a file server. Behind the `console` Compose profile, which the CLI activates when `WEB_CONSOLE_ENABLED` is on. Its API is served by `relays`                                                                                     |
| `user_code_sandbox` | Runs the JavaScript users write for sheet columns, isolated from everything else. Behind the `user-code-sandbox` Compose profile, which the CLI activates when the web console is on and a Google OAuth client is set. The console's preview and the Google Sheet notifiers use it |

## Relay registry pattern

The `relays` container uses a registry to support multiple broker adapters:

1. `RELAYS` env var lists active relays (e.g. `RELAYS=ibkr`, `RELAYS=ibkr,kraken`).
2. `registry.py` validates each name against `RelayName` (a `Literal` type in `shared/models.py`).
3. For each relay, the registry dynamically imports `relays.<name>` and calls `build_relay(relay_id, notifiers)`. A relay defined in env has its env name as id.
4. The adapter returns a `BrokerRelay` dataclass with `PollerConfig`s, `ListenerConfig`, and notifiers.
5. `main.py` starts a poll loop per `PollerConfig` and a WS listener per relay (if configured).

To add a new broker adapter, see the [`add-relay-adapter`](../.claude/skills/add-relay-adapter/SKILL.md) skill (full 11-step procedure).

## Project file structure

```
env_examples/              # Env var templates (make setup copies to .<name>)
  env                      # → .env (app config)
  env.droplet              # → .env.droplet (CLI-only deployment config)
  env.local                # → .env.local (all the local stack reads, never pushed)
  env.relays               # → .env.relays (relay-prefixed vars)
  env.test                 # → .env.test (E2E test config)
docker-compose.yml             # All services (caddy, relays, debug, market_data, console, user_code_sandbox)
docker-compose.shared.yml      # Shared-mode overlay (disables Caddy)
docker-compose.shared-network.yml # Marks SHARED_NETWORK as external
docker-compose.local.yml   # Local dev override (direct port access, no TLS)
docker-compose.test.yml    # Test stack override (env_file: !override with .env.test)
cli/                       # Python CLI (operator scripts, stdlib only)
  __init__.py              # Shared helpers (env loading, SSH, DO API, validation)
  __main__.py              # Entry point (lazy dispatch via importlib)
  core/
    deploy.py destroy.py pause.py resume.py sync.py
  env_files.py             # Which env files each stack reads (local: .env.local only)
  poll.py                  # Trigger immediate poll (relay + index)
  test_webhook.py          # Send test webhook payload
  watermark.py             # Reset poll timestamp watermark
services/                  # Business-logic services
  relay_core/              # Main container: registry + engines + HTTP API
    __init__.py            # BrokerRelay dataclass, re-exports engine types
    main.py                # Loads relays, starts pollers + listeners + API
    context.py             # Relay context singleton
    env.py                 # get_env() / get_env_int() helpers
    registry.py            # Relay registry (RELAYS → adapter loading)
    made_up_fills.py       # When the relay accepts made-up fills (local stack, or every notifier sent to the debug inbox)
    poller_engine.py       # Generic poller (dedup, fetch, parse, notify, mark)
    listener_engine.py     # Generic WS listener (connect, dedup, notify, reconnect)
    inflight.py            # In-flight order registry (listener/poller duplicate window)
    health.py              # OutageTracker — poller/listener outage + recovery alerts
    alerter.py             # Resend email delivery (opt-in, cooldown-throttled)
    unsent_errors.py       # Email about errors that no notifier of a relay can carry
    relay_models.py        # Re-export shim (shared + RunPollResponse, HealthResponse)
    relay_id.py            # RelayId — what every key of a relay is built from
    owner_id.py            # OwnerId — the user a relay, a notifier or a delivery belongs to
    versioned_db.py        # SQLite files with a schema version (console db, deliveries db)
    write_ahead_mode.py    # Puts a SQLite file in write-ahead mode
    console_dbs.py         # First step of a start with the web console on: key, upgrades, encryption
    stored_keys.py         # Which encryption keys the stored values name
    previous_key_check.py  # Entry point: is the previous encryption key still needed?
    encryption/            # Encryption of stored secrets (web console only): key file, derived keys, value format
    dedup/                 # SQLite dedup library
    notifier/              # Pluggable notification backends (BaseNotifier, one package per type: webhook/)
    console/                 # Web console backend (opt-in): the HTTP side — sign-in, sessions, /console/api
    console_db/              # Console db (web console only): every SQL statement on console.sqlite, one module per table
    deliveries/              # Deliveries db (web console only): per-notifier records, retry worker, latest trade per source
      trade_queue/           # Trades that wait to be written by a queued notifier: store, worker, upkeep, emails, the pause of a failing notifier
    user_code_sandbox/     # Client of the user code sandbox: request, deadline, what it accepts as a reply
    integration.py         # Integration — what an external service adds to the process
    routes/                # HTTP API (handle_health, handle_poll, auth middleware)
    tests/e2e/             # E2E tests (smoke + listener) + conftest with two-tier preflight
  relays/                  # Broker adapters (one package per broker)
    ibkr/                  # IBKR adapter (Flex XML poll + bridge WS listener)
      __init__.py          # build_relay()
      bridge_models.py     # Mirrored WsEnvelope types from ibkr_bridge
      flex_fetch.py        # Two-step Flex Web Service fetch (pure library)
      flex_dump.py         # CLI entrypoint (fetch + write)
      flex_parser.py       # Flex XML parser (Activity + Trade Confirmation)
      timestamps.py        # flex_to_iso(), bridge_to_iso() helpers
      fixtures/
        sanitize.py        # Sanitize raw dump → committable fixture
        activity_flex_sample.xml
        trade_confirm_sample.xml
    kraken/                # Kraken crypto exchange adapter
      __init__.py          # build_relay() — shared KrakenClient
      rest_client.py       # KrakenClient (HMAC-SHA512 auth, nonce lock)
      ws_parser.py         # WS v2 executions channel parser
      kraken_types.py      # TypedDicts for raw API shapes
  integrations/            # External services that are not brokers (web console only)
    google/                # OAuth client and calls, connected accounts, weekly refresh, file and sheet checks, adding rows
      console/             # The /console/api/google endpoints
  shared/                  # Shared models + utilities (no container)
    models.py              # Fill, Trade, BuySell, RelayName, etc.
    utilities.py           # aggregate_fills (only) — per-relay normalisers live in each adapter
    time_format.py         # normalize_timestamp() — ISO-8601 → canonical UTC
  debug/                   # Debug webhook inbox service
    debug_app.py
  console_ui/              # Web console UI (React + Mantine, built with Vite)
    src/                   # api/ (client, queries, generated types) · auth/ · shell/ · components/ (shared UI) · notifiers/ · test/
    Dockerfile Caddyfile   # Image: caddy + the pre-built dist/ (no Node build on the droplet)
    dist/                  # Built bundle — gitignored; built and shipped by the CLI
  user_code_sandbox/       # Runs users' code (Node, QuickJS), one process per run
    src/                   # supervisor (socket, queue) · run (one process) · engine (one per trade)
    tests/e2e/             # Attack tests against the real container
  market_data/             # Market data HTTP service (Yahoo Finance dividends)
    main.py errors.py utils.py
    adapters/              # MarketDataAdapter registry (singleton caching)
      yahoo.py             # YahooAdapter: YahooClient → DividendsUpcomingItem
    models/dividends.py    # DividendsUpcoming{Query,Item,Response}, TickerError
    routes/                # app.py, dividends.py, middlewares.py
    yahoo_client/          # curl_cffi + Chrome TLS impersonation
infra/
  caddy/Caddyfile          # Reverse proxy config (uses {$SITE_DOMAIN})
  caddy/sites/             # Route snippets imported inside {$SITE_DOMAIN}
    relayport.caddy        # /relays/* → relays:8000
    debug.caddy            # /debug/webhook/* → debug:9000
    market_data.caddy      # /v1/market-data/* → market_data:8001
    console.caddy          # /console/api/* → relays:8000, /console/* → console:80
types/
  typescript/              # @tradegist/relayport-types (BrokerRelay + RelayApi + MarketDataApi + ConsoleApi)
  python/                  # relayport-types PyPI package
schema_gen.py              # JSON Schema generator (Pydantic → JSON Schema)
gen_ts_barrels.py          # TS barrel generator
gen_python_types.py        # Python types generator
terraform/                 # Infrastructure as code (DigitalOcean)
```

## `services/relay_core/` package details

- **`main.py`** — reads `RELAYS`, loads adapters via the registry, initialises the relay context (`init_relays()`), starts the HTTP API, then spawns a poll loop per `PollerConfig` and a WS listener per relay (if configured). When `RELAYS` is empty, the API server starts alone (for health checks).
- **`relay_id.py`** — the `RelayId` type. A relay has an `id` (what every stored and in-memory key is built from), a `broker` (the adapter it runs) and a `name` (a label). A webhook payload carries both the `broker` and the id (`relayId`). A relay defined in env has its env name as id, so existing keys stay valid; several relays can share a broker without sharing a key.
- **`context.py`** — relay context singleton. `init_relays(relays)` is called once at startup. `get_relay(relay_id)` / `get_relays()` are available anywhere to access relay config (notifiers, retry config, poller/listener configs) without parameter threading.
- **`poller_engine.poll_once(relay_id, poller_index)`** — resolves `PollerConfig`, notifiers, and retry config from the relay context. Handles three-layer dedup (exec_id + order-level within `2 × interval` + in-flight deferral), aggregation, notify, and mark.
- **`listener_engine.start_listener(relay_id)`** — generic WS listener with per-orderId debounce buffer and auto-reconnect with exponential backoff. The buffer enforces the delivery policy:
  - fills older than `max_fill_age_s` are dropped and alerted;
  - transient send failures are retried on `retry_delays_s`;
  - a 4xx or an exhausted retry budget drops the fills and alerts.

  Nothing stays buffered until the next reconnect. Registers orderIds in `inflight.py`'s `INFLIGHT_ORDERS` for the notify+mark span so the poller defers them (one-directional by design — see the `inflight.py` module docstring). Honours the relay's optional `BrokerRelay.dedup_aliases` hook: alias keys are marked alongside real exec IDs on notify, and a fill is treated as seen when a poller-written (NULL-`order_id`) alias row exists — reconciles brokers whose two feeds render the same execution under different IDs (IBKR combo legs).

- **`health.py`** — `OutageTracker`, one per poller and per listener. A failure streak longer than `OUTAGE_ALERT_MINUTES` emails the operator (reminders per `ALERT_COOLDOWN_MINUTES`, recovery email when it clears). Pollers report each cycle — `FetchError` is a failure, `FetchConfigError` (broker rejected the configuration: expired token, invalid query) alerts on the first failure and pauses that poller for 2 h, a notify failure is not counted. Listeners report every minute from a watchdog — WS state plus the adapter's optional `ListenerConfig.health_check` (IBKR probes ibkr_bridge's `GET /health`, because a logged-out IB Gateway leaves the relay's WS open).
- **`dedup/__init__.py`** — owns the SQLite schema. Four columns on `processed_fills`: `exec_id` (PK), `order_id`, `processed_at`, `fill_ts` (listener-written execution time, read by the poller's timestamp cross-check). Idempotent `ALTER TABLE` migrations on `init_db`.
- **`relay_models.py`** — re-export shim for notifier payload contracts + relay-specific API types (`RunPollResponse`, `HealthResponse`). Listed in `schema_gen.py:SCHEMA_MODELS` under `"relay_core.relay_models"`.
- **`routes/__init__.py`** — `GET /health` (unauthenticated) and `POST /relays/{relay_id}/poll/{poll_idx}` (authenticated, 1-based index). On the local stack (the `--local-stack` argument of `docker-compose.local.yml`), and elsewhere only while `DEBUG_WEBHOOK_PATH` is set, it also registers the development-only `POST /relays/{relay_id}/fake-fill` (`routes/fake_fill.py`), which sends one or more made-up fills through the listener's dispatch path; `FAKE_FILL_RELAYS` loads a relay without its adapter for it. The local stack alone also has `POST /relays/{relay_id}/fake-failing-days` (`routes/fake_failing_days.py`), to see within minutes how a failing notifier is paused.
- **`env.py`** — `get_env(var, prefix, suffix, default)` and `get_env_int(...)`. Resolution order: `{prefix}{var}{suffix}` → `{var}{suffix}` → `default`.

## `services/relays/` adapter details

Each adapter is a small package that wires broker-specific logic into the generic engines. The only required contract is `build_relay(relay_id, notifiers) -> BrokerRelay`. See per-adapter `CLAUDE.md` files for specifics (IBKR uses Flex XML + bridge WS; Kraken uses REST + native WS v2). Cross-cutting conventions (fee normalisation, timestamp normalisation, option contracts) live in [services/relays/CLAUDE.md](../services/relays/CLAUDE.md).

## Notifier package

- **`NOTIFIERS` env var** controls active backends (`NOTIFIERS=webhook`). Empty = no notifications (dry-run).
- **Prefix support** — adapters pass `IBKR_` to read from `IBKR_TARGET_WEBHOOK_URL`, etc. Enables per-relay destinations.
- **Suffix support** — `_2` suffixed env vars enable separate destinations for multi-account pollers.
- A notifier's constructor takes a typed config and never reads env. `from_env()` builds one from env vars; the web console builds one from its console db.
- Adding a new backend: create `services/relay_core/notifier/<name>.py` with a class extending `BaseNotifier`, add to `REGISTRY`. Its `from_env()` must validate all required env vars and raise `SystemExit` on misconfiguration.
- Webhook requests carry `X-Signature-256` (HMAC-SHA256 of the body) and `X-Delivery-Id` (content-derived dedup key, auto-computed on `WebhookPayloadTrades`). Delivery is at-least-once — see "Delivery semantics" in the README.

## Web console

Opt-in via `WEB_CONSOLE_ENABLED`; with the flag off none of it runs. Plan and phases: [console-plan.md](console-plan.md).

- **Code layout** — three packages in `services/relay_core/`, split by who needs the code. `console/` is the HTTP side only, the backend of the UI: one package per feature (`auth/`, `notifiers/`, `sandbox_code/`) with its routes and logic, plus shared modules (`api.py`, `app.py`, `models.py`). `console_db/` holds every SQL statement on the console db file, one module per table. What the engines use with no request involved sits with them: for notifiers, `notifier/records.py`, one package per type (`notifier/webhook/`, `notifier/google_sheet/`), `relay_scope.py` and `env_import.py`. Nothing in `console_db/` or `notifier/` imports from `console/`.
- **Console db** — SQLite at `/data/config/console.sqlite` on the `relay-config` volume. Holds the notifiers, the users with their sign-in sessions, the Google accounts they connected, and markers (the one-time env import ran, which encryption key is in use).
- **Deliveries db** — `services/relay_core/deliveries/`, SQLite at `/data/config/deliveries.sqlite` on the same volume. One row per owner, relay, payload (`deliveryId`) and notifier: `delivered`, `retrying`, `waiting`, `failed` or `skipped`. `notify()` writes it while it dispatches (only from the two call sites that mark fills afterwards). When one notifier fails with a retryable error while another succeeds, its row is committed as `retrying` with the payload before the fills are marked, and a background worker (`deliveries/retries.py`, started by `main.py`) re-sends it on `DELIVERY_RETRY_DELAYS_S`. When every notifier fails, nothing is queued: the fills stay unmarked and the engines retry as they do without the console. Exists only with the console on, because its rows are keyed on the console db's notifier ids.
- **Trade queue** — `services/relay_core/deliveries/trade_queue/`, in the deliveries db. For a notifier that is a `QueuedNotifier` (`notifier/queued_notifier.py`; the Google Sheet notifier is the only one), `notify()` sends to every other notifier first and then commits the trades, encrypted and in parts of 25, as a `waiting` row. That commit counts as delivered, also for a relay's only notifier, and the engine marks the fills; a commit that fails raises and marks nothing. A trade is remembered by a hash of its broker identifiers, so a re-send that carries other fills does not queue it twice. Four worker threads then write one part at a time per owner, the owner served longest ago first: each commits "about to send" before the write and deletes the part with the commit of its progress, so a crash can write a part again (three times at most) but not lose it silently. A second thread expires trades every minute, in plain SQL, and sends the emails. Before anything is run or asked for a part, the worker checks two limits: the writes of the destination (`take_write_place`) and 1,000 rows per owner and hour, counted in the same db. Over one, it holds back the whole notifier until there is room; that is a wait, not a failure. A notifier that fails without one success for 7 days, or for as long as it keeps trades, is paused by a job on the event loop (`failing_notifiers/`), which warns its owner a day before. The stop signal lets writes in progress finish. With 0 days, or a full queue (5,000 trades per owner), the trades are sent directly from the engine's thread instead (`notifier/direct_send.py`): within 15 seconds, in the same parts, each remembered once written, and given up for good after three sends without an answer. Such a notifier has no place for a payload's `errors`: when a relay has no other kind, the engines email its owner that there were some (`unsent_errors.py`, once per relay and day).
- **Latest trades** — in the deliveries db, the latest trade each relay sent from each source, encrypted, for the user who writes code for it. `notify()` hands the trades to one thread (`deliveries/latest_trade_recorder.py`) through a bounded queue and goes on, so keeping one can neither delay nor fail a delivery. The owner can turn it off per relay, which deletes them.
- **Preview of sandbox code** — `console/sandbox_code/` runs a user's unsaved code in the `user_code_sandbox` container, on invented trades and on the latest trades of their relays. It has threads of its own and allows one run per user, because a run can take 15 s.
- **Source of truth** — with the flag on, the registry loads notifiers from the console db. The first boot imports the env-defined notifiers once; after that the console db wins and notifier env vars are ignored.
- **Live reload** — a change made through the API is written to the console db, then each relay's `notifiers` list is replaced with a newly built one. The engines read that list per dispatch, so the next delivery uses it. No restart.
- **API** — `/console/api/*` in the `relays` process (it is the only process that can swap notifier instances and run a real test delivery). Session-cookie auth: a user signs in with a user name and a password, checked against an Argon2id hash in the users table, and each session belongs to a user. A required custom header on state-changing requests, a per-client login throttle, and a cap on password checks running at once.
- **Users** — one today, the admin. At every start `console.auth.users.sync_admin_from_env()` (the users table itself is in `console_db/users.py`) creates the admin or updates it from `CONSOLE_USER` / `CONSOLE_PASSWORD`, and a changed password ends the admin's sessions. The admin's id is random and permanent.
- **Ownership** — every notifier, delivery row and running relay has an owner (`relay_core/owner_id.py`), who is a user; the admin owns everything today, relays defined in env included. Code reaches owned rows only through a store bound to one owner (`OwnedNotifiers`, `OwnedGoogleConnections`, `OwnedDeliveries`, `OwnedLatestTrades`), which puts that owner in every statement; a handler takes the owner from the session, an engine from the running relay. A notifier applies to a relay only when both have the same owner, and `notify()` refuses to send otherwise. Only the retry worker, the weekly refresh of Google accounts and the startup's encryption go through every owner's rows (`all_owners.py` in `deliveries/` and `console_db/`).
- **Versioned files** — both files carry a schema version (`PRAGMA user_version`, `relay_core/versioned_db.py`) and are refused when it is not the one the build reads. There is no upgrade from one version to the next: the start refuses the file and says to delete it. `console_dbs.prepare_console_dbs()` runs first at startup: it checks the encryption key, opens both files, syncs the admin from env and does a key change.
- **Google Sheet notifier** — `notifier/google_sheet/`: the user's code turns each trade into the cells of a row, and the rows of a part are added to a sheet in one request. The core does not import the code that asks Google: it defines what it needs (`SheetAccess`), `services/integrations/google/sheet_access.py` implements it, and `main.py` registers it before the relays load. Before each write the file is checked, because Google accepts rows for a file in the bin, and so is the sheet, whose current name the write needs. One write at a time goes to a file, whoever's it is. `integrations/google/request_limits.py` counts every request to the Sheets API, in memory: 250 writes a minute in all (each with its read), 5 of them guaranteed to each user with an enabled sheet notifier, 50 per Google account, and 40 other reads. The host is emailed when a total is used up. A save asks the sandbox whether the code parses and Google whether the sheet can be written to, before the lock that guards changes. In the console's form, the user picks the file in Google's own window and writes the code in an editor that knows `$context`, the one object the code reads (`relay_core/user_code_sandbox/context.py`).
- **Google accounts** — a user connects one with Google's sign-in, whose page also has them pick a spreadsheet (scope `drive.file`: only the picked files). The code is an integration, `services/integrations/google/`, outside the core: it imports the core, and `main.py` builds it and passes its endpoints and background job in. The table and the API models are in the core. `google/console/` holds the routes and the sign-ins under way, in memory: a random `state`, single use, tied to the session, with a PKCE verifier that never leaves the relay. `google/connections.py` holds the rules of a stored account: one lock per Google account around every refresh, sign-in and disconnect, and a revocation at Google only when no other user has the same account. When Google ended an access, its owner gets one email with the notifiers that stopped; a reconnection offers the files of those notifiers in Google's window, checks each one, and has the waiting trades tried at once. In the browser, the console opens Google in a window of its own; Google sends that window to a page of the console, which removes the code from its address before anything else, posts it once, and tells the page that asked through a `BroadcastChannel`, by the public id of the sign-in. Calls to Google run in a small thread pool of their own, so they cannot starve the engines.
- **Encryption** — notifier settings and secrets, the tokens and identity of connected Google accounts, payloads waiting for a retry, trades waiting to be written, latest trades, and the last error of each notifier's code, are stored encrypted (AES-256-GCM), each tied to its owner, row and column; book-trade dedup keys are stored as a keyed hash. The key is a file mounted into `relays` only and read once at startup (`relay_core/encryption/`). A missing or wrong key stops the start before anything is written. The CLI creates and pushes it, and refuses to replace the droplet's key with another one ([cli/CLAUDE.md](../cli/CLAUDE.md)).
- **Contract** — `services/relay_core/console/models.py`, exported to TypeScript as the `ConsoleApi` namespace. Secrets are write-only: responses carry only a set/unset status and a short hint.
- **UI** — `services/console_ui/`: a React single-page app (Mantine, TanStack Query, React Router) served under `/console/`. It imports its API types from the generated `ConsoleApi` namespace, so a backend contract change it does not follow fails the typecheck. Every form is a drawer with its own route (`/console/notifiers/<id>`).
- **Routing** — `infra/caddy/sites/console.caddy` sends `/console/api/*` to `relays:8000` and the rest of `/console/*` to the `console` container. Caddy orders `handle` blocks by path specificity, so the API route wins regardless of file order.
- **Build and delivery** — the droplet never builds it. On `make sync LOCAL_FILES=1` / `make deploy` the CLI builds the bundle locally as its last pre-deploy check (`npm ci` + `npm run build`, in an environment stripped of the `.env` secrets) and ships `services/console_ui/dist/` with a second rsync; the `console` image copies it in. See [cli/CLAUDE.md](../cli/CLAUDE.md).
- **On/off** — the `console` service sits behind a Compose profile. `cli/__init__.py::_compose_profiles` returns it when `WEB_CONSOLE_ENABLED` is on, so with the flag off the container is neither built nor started (which is also why the E2E and local stacks do not need a bundle).

## User code sandbox

A user of the Google Sheet notifier writes a small JavaScript function that turns a trade into the cells of a sheet row. It runs in `services/user_code_sandbox/` and nowhere else.

- **Three layers** — the code runs in QuickJS compiled to WebAssembly, which has no access to its host; that runs in a Node process started for one run and killed after 10 s; that runs in a container without network, secrets or a writable disk. A fresh engine per trade and a fresh process per run leave nothing for the next one.
- **The socket** — the container has no network, so `relays` reaches it through a Unix socket on a 64 KB in-memory volume, which `relays` mounts read-only. One connection per run, one line each way: the request is `delivery`, `check` or `preview` followed by JSON, the reply is the milliseconds the request waited for its turn (written by the supervisor), then JSON. The supervisor reads only that first word: the rest is read in the process of the run.
- **The supervisor** takes the requests and runs one at a time: deliveries first, then the checks of a save (`check`: the code is only parsed), then previews. The relay sends one preview at a time, the user served longest ago first, so that a user with slow code takes one turn in each round. It is in the container and not in the relay, because a relay that restarts would forget the run it had started.
- **The relay's client** (`relay_core/user_code_sandbox/`) has one deadline for the whole exchange and reads the reply as if the user's code had written it. `UserCodeError` and `SheetRowError` mean that the user's code failed, `SandboxError` that the container did.
- **Every run has a system user of its own** (`runUser.ts`), so Linux refuses code that escaped both the engine and Node any access to another run, to the requests waiting in the supervisor and to the socket. For this, the supervisor is root in the container, with the three capabilities it needs to change user and to kill; the runs have none. After a run, everything of its user is killed before the next one starts. An init process clears away what is left of killed processes.
- **The separation is checked at every start** (`separationCheck.ts`), on the kernel the container really runs on. If a run could reach another one, the supervisor or the socket, the supervisor exits before it opens the socket. Docker starts it again and again, and the relay gets "cannot be reached" until it is solved: `docker compose logs user_code_sandbox` says what was allowed.
- **Nothing of a run outlives it** — files cannot be written, processes are killed by user, and the kernel's objects that belong to neither (System V shared memory, message queues and semaphores, POSIX message queues) are turned off with `sysctls`, which the supervisor checks at every start. After a run that was killed, the supervisor has code parsed that does nothing: when that is killed too, it exits and Docker starts the container again.
- **Node is named by version and digest** in the Dockerfile, and the supervisor refuses to start on a Node older than the one that fixes a fault a run could use (`MIN_NODE_VERSION`).
- **What remains** — a hole in the engine together with a second one, in Linux itself or in the supervisor.

A diagram and the path of a request are in [CONTRIBUTING.md](../CONTRIBUTING.md#user-code-sandbox).

Rules: [services/user_code_sandbox/CLAUDE.md](../services/user_code_sandbox/CLAUDE.md).

## Dedup package

- `processed_fills` schema: `exec_id TEXT PRIMARY KEY`, `order_id TEXT` (NULL for poller-written rows; populated for listener-written rows), `processed_at`, `fill_ts INTEGER` (listener-written only — the real-time execution time the poller compares its own timestamps against).
- Write paths: `mark_processed_batch` (exec_id only, poller) and `mark_processed_batch_with_orders` (listener).
- Read paths: `get_processed_ids` (exec_id set lookup, poller), `get_processed_rows` (exec_id → `order_id` mapping — the listener uses the NULL/non-NULL distinction to gate dedup-alias hits), and `get_recently_processed_order_ids` (relay-prefixed + time-windowed, ignores NULL-order_id rows).
- Dedup key priority: `ibExecId → transactionId → tradeID`, resolved in `services/relays/ibkr/flex_parser.py` at parse time.

## Models — three locations

| File                                     | Domain                        | Contains                                                                                                                                                                                                    |
| ---------------------------------------- | ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `services/shared/models.py`              | CommonFill primitives         | `Fill`, `Trade`, `OptionContract`, `BuySell`, `AssetClass`, `OrderType`, `Source`, `RelayName`                                                                                                              |
| `services/relay_core/notifier/models.py` | Notifier payload (outbound)   | `WebhookPayloadTrades`, `WebhookPayload`                                                                                                                                                                    |
| `services/relay_core/relay_models.py`    | Relay API (outbound)          | Re-exports notifier payload + `RunPollResponse`, `HealthResponse`                                                                                                                                           |
| `services/relay_core/console/models.py`  | Web console API (UI contract) | `NotifierView`, `NotifierCreate`, `NotifierPatch`, session and error models — TypeScript only. The settings of a type are defined in `notifier/webhook/settings.py` and `notifier/google_sheet/settings.py` |

`shared/models.py` (key `"shared"`) and `relay_core/relay_models.py` (key `"relay_core.relay_models"`) are both listed in `schema_gen.py:SCHEMA_MODELS` so they regenerate via `make types`.

## Env file flow

```
.env         ─┐
.env.relays  ─┤── env_file: in docker-compose.yml ──▶ relays container
              │
.env.local   ─── env_file: !override in docker-compose.local.yml + --env-file ──▶ local stack, which reads no other file (never pushed)
.env.droplet ─── CLI only (never pushed to container)
.env.test    ─── env_file: !override in docker-compose.test.yml ──▶ test containers
```

All secrets are injected via `env_file:` in `docker-compose.yml`. Caddy reads `SITE_DOMAIN` from its `environment:` block — the Caddyfile uses `{$SITE_DOMAIN}` syntax.

## Deployment modes

Controlled by `DEPLOY_MODE` in `.env.droplet`:

- **Standalone** — Terraform creates a fresh droplet + firewall + reserved IP; CLI rsyncs + pushes env files + brings the stack up.
- **Shared** — Multiple projects share a single droplet and a single Caddy. Set `SHARED_NETWORK` in `.env`. CLI applies `docker-compose.shared.yml` (disables Caddy) + `docker-compose.shared-network.yml` (joins the external network).

See [cli/CLAUDE.md](../cli/CLAUDE.md) for the full deploy/sync rules and rsync invariants.

## Authentication

- `/relays/*` endpoints require `Authorization: Bearer <API_TOKEN>`.
- `/v1/market-data/*` endpoints require `Authorization: Bearer <MD_API_TOKEN>` (separate token).
- HMAC-safe comparison via `hmac.compare_digest`.
- Webhook payloads are signed with HMAC-SHA256 (`X-Signature-256` header).
- `/console/api/*` (web console, opt-in) uses a password login and a server-side session cookie; `API_TOKEN` is not accepted there.

## Local development

- `.venv` is the project's virtual environment (`make setup` creates it from Homebrew Python).
- `relayport.pth` adds `services/debug/`, `services/`, `services/relay_core/` to `sys.path`.
- `docker-compose.local.yml` adds `:ro` bind mounts so local source shadows the image's COPY'd files — code changes are visible on container restart, no rebuild.
- `make dev` is the dev session: the local stack, `docker compose watch` restarting a service when its source changes (`develop.watch` in `docker-compose.local.yml`), and the web console's Vite dev server.
- `.env.local` (gitignored, never pushed) is the only env file the local stack and the CLI's local commands read, so no production value reaches them.
- `DEFAULT_CLI_ENV` in `.env.droplet` selects local vs prod for `make sync` and `make logs`.

## Auto-loaded vs on-demand instructions (this repo's setup)

This repo splits AI instruction files into three layers:

| Layer                             | Location                         | When loaded by Claude                               |
| --------------------------------- | -------------------------------- | --------------------------------------------------- |
| **Always-on rules**               | Root `CLAUDE.md`                 | Every session                                       |
| **Directory-scoped rules**        | `<dir>/CLAUDE.md`                | On demand, when Claude reads a file in that subtree |
| **Playbooks**                     | `.claude/skills/<name>/SKILL.md` | Only when the skill is invoked                      |
| **Architecture prose** (this doc) | `docs/ARCHITECTURE.md`           | Not auto-loaded — read on demand via Read/Grep      |

The same split is mirrored to GitHub Copilot via `.github/copilot-instructions.md` (universal) and `.github/instructions/*.instructions.md` (path-scoped with `applyTo:` frontmatter). See [docs/INSTRUCTION_FILES.md](INSTRUCTION_FILES.md) for the maintenance contract.
