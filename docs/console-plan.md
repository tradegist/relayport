# Web console — implementation plan

Status: **phases 0 and 1 implemented** (backend foundations, then the console shell and notifiers UI, all behind `WEB_CONSOLE_ENABLED`), and **the first part of phase 2 implemented** (the per-notifier delivery records and their retries; not merged or deployed yet). The Google Sheet notifier and phases 3–5 are not started. Plan agreed 2026-12-20. This document is a self-contained handoff for whoever implements a phase. It records what was decided and what is still open, so none of it has to be re-derived.

## Goal

Give the operator a web UI for RelayPort, which today is configured only through env files and has no UI at all.

The finished console is a single dashboard page showing:

- **Relays** — how many are connected and their health, with add / edit / delete.
- **Alerts** — the latest operational alerts, with a detail view.
- **Trades** — the latest trades received and notified, with a detail view listing the notifiers that were triggered.
- **Notifiers** — the configured notifiers, with add / edit / delete.

It ships in phases. The first usable milestone is deliberately narrow: **see, add, edit and delete notifiers**, with Webhook as the existing type. A new **Google Sheet** notifier (append each received trade to the operator's spreadsheet) follows immediately after; its design is to be discussed once the core is built.

## What the current code implies

These findings come from reading the code, and they are why the first phase is backend work.

- **Configuration is read from env once, at boot.** Nothing can change a notifier without a redeploy.
- **Notifiers are built from env vars only.** [notifier/\_\_init\_\_.py](../services/relay_core/notifier/__init__.py) reads `NOTIFIERS` with a relay prefix, and [webhook.py](../services/relay_core/notifier/webhook.py) reads its own vars in the constructor. The result is at most one webhook per relay.
- **Live reload is cheap.** Both engines read `relay.notifiers` when they dispatch, and the poller snapshots it at the start of a cycle. Replacing that list applies a change without a restart.
- **A second notifier changes delivery semantics.** `notify()` lets fills be marked processed when any one backend succeeds. With a webhook plus a Google Sheet, a failed Sheet write was lost for good, with only an alert email. The deliveries db (first part of phase 2) closes this when the console is on: the failed notifier is queued and retried. With the flag off the behaviour is unchanged.
- **Zero notifiers means trades are marked and never sent.** `notify()` returns normally when the list is empty. Deleting the last notifier needs an explicit warning.
- **The `_2` notifier suffix is documented but never loaded.** `env_examples/env.relays` lists `IBKR_TARGET_WEBHOOK_URL_2`, but [registry.py](../services/relay_core/registry.py) calls `load_notifiers(prefix=...)` with no suffix. The import step can ignore suffixed notifier vars.

## Decisions

### Decided

Confirmed by the project owner on 2026-12-20. Treat these as settled.

| Topic           | Decision                                                                                                                                 | Consequence                                                            |
| --------------- | ---------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------- |
| Stack           | React, TypeScript and the Mantine UI library                                                                                             | A Node toolchain joins a Python repo                                   |
| Placement       | A new service in this repo                                                                                                               | Follows the checklist for a new routed service                         |
| Exposure        | Served on the public domain, behind a login                                                                                              | Auth is part of the first phase, not an add-on                         |
| Source of truth | A `WEB_CONSOLE_ENABLED` flag. When on, env-defined notifiers are imported into the store once; from then on the store wins on every boot | Notifier env vars are ignored after the import, with a startup warning |
| Flag off        | Behaviour is exactly as today (env only)                                                                                                 | Headless deployments are unaffected                                    |
| Secrets at rest | Plaintext in SQLite for now                                                                                                              | Same trust boundary as `.env` on the droplet; revisit in phase 5       |
| Bundle delivery | The CLI builds the UI bundle locally during deploy and ships only the built bundle                                                       | No `node_modules` and no Node build on the droplet                     |

Also confirmed by the project owner on 2026-12-20, after being put forward as recommendations:

| Topic                 | Proposal                                                        | Reason                                                                            |
| --------------------- | --------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| Where the API lives   | Inside `relay_core`, not in a separate backend                  | Only that process can swap notifier instances live and run a real test-send       |
| Public paths          | `/console/*` for the UI and `/console/api/*` for the API        | One route prefix; a session cookie can be scoped to `/console`                    |
| Auth                  | A `CONSOLE_PASSWORD` login issuing a server-side session cookie | No third-party dependency; `API_TOKEN` stays for machine calls                    |
| Config store          | SQLite on a new named volume                                    | Matches the dedup and meta stores; survives deploys                               |
| Console container     | Stock `caddy:2-alpine` with the bundle copied into the image    | UI and API swap in the same `docker compose up`; a missing bundle fails the build |
| Build hook            | A generic hook on `CoreConfig`, called from `_sync_local_files` | One change covers `sync` and both deploy modes                                    |
| Env-defined notifiers | Imported and then editable, not shown as read-only rows         | The owner wants to edit and delete existing notifiers                             |
| Disabled notifier     | Trades received while it is disabled are skipped, not queued    | Simplest model; the UI must say so                                                |

### Chosen during phase 0

Implementation choices made while building the backend. They are in the code; change them deliberately.

| Topic            | Choice                                                                                             | Reason                                                                                      |
| ---------------- | -------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| Session lifetime | 24 hours, `CONSOLE_SESSION_HOURS` (1–720)                                                          | Short enough for a console holding secrets; adjustable without a code change                |
| Password         | At least 12 characters, checked at boot                                                            | It is the only barrier in front of a public API                                             |
| Login throttle   | 5 attempts per client in 15 minutes, then `429`                                                    | In memory; keyed on the first `X-Forwarded-For` hop, which Caddy sets                       |
| CSRF             | State-changing requests need an `X-RelayPort-Console` header                                       | Holds even where `SameSite` is not enforced                                                 |
| Session binding  | A session stores a fingerprint of the password                                                     | Changing `CONSOLE_PASSWORD` signs everyone out                                              |
| Machine token    | `API_TOKEN` is not accepted on console routes                                                      | One auth path; the bearer token keeps its current reach                                     |
| Secret hint      | Last 4 characters, only for secrets of 16+ characters                                              | Enough to tell which secret is set without helping to guess it                              |
| Test payload     | The normal trades payload with `data: []` and a marker in `errors`                                 | A receiver that books trades has nothing to book; no contract change                        |
| Type export      | New `ConsoleApi` TypeScript namespace; not in the Python types package                             | The console API is a UI contract, not the public webhook contract                           |
| Import scoping   | A relay with any relay-prefixed notifier var gets its own notifier; the rest share the generic one | Mirrors how the registry resolves env today                                                 |
| Routing          | No Caddy snippet in phase 0                                                                        | The API stayed off the public internet until the UI shipped (phase 1 added `console.caddy`) |

### Chosen during phase 1

Implementation choices made while building the UI and its delivery. Where one departs from a row above, this table is what the code does.

| Topic                     | Choice                                                                                                                              | Reason                                                                                                                                                                |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Versions                  | React 19.3, Mantine 9.9, React Router 8, TanStack Query 5, Vite 8, Vitest 5, TypeScript 6.0                                         | Current at the time. Mantine 9 does require React 19.2+ (checked against the registry). TypeScript stays on 6.0 because typescript-eslint does not support 7 yet      |
| When the bundle is built  | As the last pre-deploy check (`_run_checks`), not inside `_sync_local_files`                                                        | A standalone `make deploy` runs Terraform between the checks and the rsync; building first means a failed build leaves nothing half-provisioned                       |
| Hook shape                | `CoreConfig.build_artifacts_fn` (build) plus `CoreConfig.artifact_dirs` (what to ship)                                              | The build can fail and belongs with the checks; shipping is a fixed list and belongs with the rsync                                                                   |
| Bundle on every deploy    | Built and shipped on every file-syncing deploy, whether or not the flag is on                                                       | Turning the flag on later then needs only `make sync`. It is also required: see the rsync note under "Build and deploy"                                               |
| Build environment         | `npm ci` and `npm run build` run with only `PATH`, `HOME`, locale, proxy and npm settings                                           | The CLI's environment holds every secret in `.env`. None belongs in third-party build tooling, and Vite embeds any `VITE_*` variable in the public bundle             |
| npm lifecycle scripts     | Off (`ignore-scripts=true` in `services/console/.npmrc`)                                                                            | No dependency needs one; a compromised package then cannot run code at install time                                                                                   |
| Flag-off container        | A Compose **profile**, not a replica count                                                                                          | Compose builds a scale-zero service on `up --build`, which would fail without a bundle in the E2E and local stacks. A service behind an inactive profile is not built |
| Local UI development      | Vite dev server proxying `/console/api`; the proxy drops `Secure` from the session cookie                                           | Safari refuses a `Secure` cookie on `http://localhost`. The switch lives in the dev server only: the backend is unchanged                                             |
| Checks                    | The UI's lint, typecheck and tests are part of `make lint`, `make typecheck` and `make test`                                        | One set of commands for the whole repo, and the CLI's pre-deploy checks cover the UI with no core change                                                              |
| Table columns             | Name, Type, Destination, Applies to, Status. No "Last delivery" column yet                                                          | A column that reads "no deliveries recorded yet" on every row is noise. It arrives with the deliveries db (phase 2)                                                   |
| Type picker               | None while Webhook is the only type                                                                                                 | A one-option picker is a wasted step. It arrives with the Google Sheet notifier                                                                                       |
| Destination in the list   | Host only; the full URL is shown in the edit drawer                                                                                 | Webhook URLs often carry a token in the path or query                                                                                                                 |
| Relays without a notifier | A banner whenever a relay has no enabled notifier, and a confirmation before a pause or delete that leaves one in that state        | Generalises "deleting the last enabled notifier": with scoped notifiers a single relay can lose delivery while others keep it                                         |
| "Pause instead"           | Offered when deleting an enabled notifier, with wording that it does not keep trades flowing                                        | Pausing keeps the settings but leaves the same relays without a notifier as deleting                                                                                  |
| Session end               | Any API `401` drops the session client-side and shows the login; a deep link is restored after signing in                           | One rule covers expiry, logout elsewhere and a changed password                                                                                                       |
| Security headers          | The console container sends a Content-Security-Policy that allows only its own origin (inline styles excepted, which Mantine needs) | The page handles secrets; nothing it loads should come from elsewhere                                                                                                 |

### Chosen during phase 2, part 1 (deliveries db)

The five design points were proposed and agreed by the project owner on 2026-12-21 before any code was written. The rows marked "implementation" were chosen while building; change them deliberately.

| Topic                                   | Choice                                                                                                                                                                                                                  | Reason                                                                                                                                                                               |
| --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Storage                                 | Its own SQLite file, `/data/config/deliveries.db`, on the existing `relay-config` volume (`DELIVERIES_DB_PATH`). Code in `relay_core/deliveries/`                                                                       | Keeps high-churn rows out of the file that holds secrets; no Compose change                                                                                                          |
| When active                             | Only with `WEB_CONSOLE_ENABLED` on                                                                                                                                                                                      | Rows are keyed on the store's notifier ids; env-built notifiers have none, and there is at most one per relay, so a partial failure cannot happen                                    |
| Record                                  | One row per payload (`deliveryId`) and notifier: state, attempts, last error, times, and a snapshot of the notifier's name                                                                                              | The `deliveryId` already exists, is content-derived and stays the same across retries                                                                                                |
| States                                  | `delivered`, `retrying`, `failed`, `skipped`                                                                                                                                                                            | Match the "Delivery" row of the status table under "UX guidelines"                                                                                                                   |
| Retention                               | 30 days (`DELIVERY_RETENTION_DAYS`), pruned at startup and daily; a `retrying` row is never pruned                                                                                                                      | Same as the fill audit log                                                                                                                                                           |
| Trade content                           | A payload is stored only while its row is `retrying`, and dropped when the row resolves                                                                                                                                 | Keeping it for every delivery puts account data in a second place; that decision belongs to phase 3, which needs it                                                                  |
| Mark-after-notify                       | Fills are marked only after every notifier either received the payload or has a committed `retrying` row holding it. A retry that cannot be committed raises and nothing is marked                                      | The row is the only place the payload lives once the fills are marked                                                                                                                |
| Every notifier fails                    | Unchanged: nothing is marked, the engines retry as before (listener backoff, next poll cycle). Rows are written as `failed`, with `is_resent_by_engine` set                                                             | With a single notifier, which is every deployment today, delivery behaves exactly as before and deliveries are only recorded                                                         |
| One fails, another succeeds             | The failed one is queued as `retrying`, the fills are marked, and only the delivery retry worker sends it again                                                                                                         | This is the case that used to lose a delivery                                                                                                                                        |
| Alternative not taken                   | Letting the delivery retry worker own every retry, the all-fail case included                                                                                                                                           | More uniform and restart-proof, but it replaces the listener's retry and drop logic and removes the poller as a safety net                                                           |
| Re-send of the same delivery            | A notifier whose row is `delivered` or `retrying` is not sent it again. Only for payloads with trades                                                                                                                   | Covers a crash or failed mark after a partial send. An errors-only payload hashes its error text, which can repeat                                                                   |
| Retry schedule                          | `DELIVERY_RETRY_DELAYS_S`, default `60,300,900,3600,21600` (5 retries, giving up about 7 h 20 min after the first failure); `none` disables. A worker looks for due rows every 30 s                                     | Long enough to cover an outage the operator fixes the same day; one global setting, no per-relay override                                                                            |
| What is retried                         | 5xx, timeouts and network errors. A 4xx is `failed` at once                                                                                                                                                             | Same rule as the in-call retries and the listener backoff                                                                                                                            |
| Configuration used by a retry           | The notifier's current stored configuration, by id                                                                                                                                                                      | Correcting a URL or a secret fixes the pending retries too                                                                                                                           |
| Alerts                                  | The first failure emails as before. Retries are silent. Giving up sends one "delivery failed, no more retries" email per notifier, subject to the cooldown                                                              | One email when it starts, one when data is lost                                                                                                                                      |
| Disabled notifier                       | Skipped, not queued, and recorded: a paused notifier in the relay's scope gets a `skipped` row per delivery; an out-of-scope one gets no row. A retry due while paused ends as `skipped`; deleting ends it as `failed`  | The row is what lets the console answer "why did this trade not reach my sheet"                                                                                                      |
| Not recorded                            | `poll --replay`, test deliveries, and the listener's preliminary (no-commission) sends                                                                                                                                  | They re-send on purpose or share a `deliveryId` with the real delivery, which a recorded row would hold back                                                                         |
| Console in this part                    | One thing: the "Last delivery" column, from a per-notifier summary on `GET /notifiers` (`deliverySummaries`). No delivery list, detail or Resend                                                                        | Those are phase 3                                                                                                                                                                    |
| Deliveries db failures (implementation) | Recording a final outcome is best-effort: an unreadable or unwritable deliveries db never stops a delivery. Only an uncommitted retry raises                                                                            | The deliveries db is secondary to delivering trades                                                                                                                                  |
| `is_resent_by_engine` (implementation)  | A `failed` row says whether the engine sends the fills again (every notifier failed) or the relay gave up. Only the second kind is counted as "lost"                                                                    | A re-send that picked up other fills has a new `deliveryId`, so the first kind can stay `failed` after its trades were delivered; counting it would state a loss that did not happen |
| Status when unreadable (implementation) | `deliverySummaries` is `null` when the deliveries db cannot be read, and the column shows "Unknown"                                                                                                                     | "No deliveries yet" would claim something the console does not know                                                                                                                  |
| Stored and logged text (implementation) | The stored error is an HTTP status or an exception type, never a message. Logs name a notifier by id, not by name                                                                                                       | Transport error messages embed the destination URL; a notifier's name is free text                                                                                                   |
| Column header (implementation)          | The on/off switch column is now headed "On"; the list switches to cards below 760 px instead of 620 px                                                                                                                  | "Status" now belongs to the delivery column; six columns need more room                                                                                                              |

### Google Sheet notifier

Decided by the project owner on 2026-12-21, before any design work. These say what the notifier does; how each is built is still open (see "Open questions").

- **Authentication: a Google sign-in flow**, not a service-account key. After signing in, the operator selects one Google Sheets file from their Drive, and the notifier gets access to that file.
- **Layout: one row per trade**, not per fill.
- **Columns are defined by the operator in JavaScript.** The form shows the trade fields a notifier can send. The operator writes code that reads those fields, transforms them if needed (`const tick = ticker.toLowerCase()`) and returns an array (`return [tick, volume]`). Each element of the array is one cell, so that example writes rows of two columns.
- **No duplicate handling in the notifier.** Deduplication happens upstream. Once the notifier is called, it writes the row. This relies on per-notifier retries (next point).
- **Retries are per notifier.** When one notifier fails and the others succeed, only the failed one is retried. A notifier that already received a trade is not sent it again. Built in the first part of phase 2 (see "Deliveries db" under "Architecture"); the limits are listed under "Open questions".
- **Failures are handled like any other notifier's**: the error is logged, an alert email is sent when alerts are enabled, and the failure is stored so the console can show it, with a retention limit. The store is the deliveries db (built in the first part of phase 2).
- **The form asks for two things**: the file, chosen while connecting the Google account, and the sheet (tab) to write to, chosen from a dropdown listing the file's sheet names.

## Architecture

```
Browser
   │  https://trade.example.com/console/...
   ▼
Caddy ──── /console/api/* ───▶ relays:8000          (aiohttp, existing process)
   │                           ├─ session auth
   │                           ├─ notifier CRUD + test-send
   │                           └─ config store (SQLite, named volume)
   └────── /console/*     ───▶ console:80     (static bundle, SPA fallback)
```

### Notifier refactor

- Each notifier type gets a Pydantic config model with `ConfigDict(extra="forbid")`, joined into a discriminated union on `type`.
- Notifier constructors take a typed config. A separate builder creates that config from env, so the flag-off path behaves exactly as today.
- The alert formatter stops reading private attributes (`getattr(notifier, "_url")`) and calls an explicit description method instead.
- `DEBUG_WEBHOOK_PATH` keeps overriding every webhook URL. The console must show that the override is active, or the displayed destination is misleading.

### Config store

- `services/relay_core/console/store.py`, with its SQLite file at `/data/config/console.db` on the `relay-config` named volume.
- It follows the existing SQLite rules: connections created inside the worker thread, explicit `commit()` after every write, PRAGMA-gated and race-safe migrations.
- Notifier row: `id`, `type`, `name`, `enabled`, `relays` (null means all relays), `settings` (non-secret fields), `secrets`, `created_at`, `updated_at`.
- The API never returns secrets. It returns "set" plus a short hint (for example the last four characters).

### Import from env

- Runs once, when `WEB_CONSOLE_ENABLED` is on and the store has never been seeded. A marker row records that it ran.
- It resolves notifiers the way the registry does today (relay prefix, then the generic fallback). A relay with no relay-prefixed notifier var uses the generic config: if every relay does, that becomes one notifier for all relays, otherwise it is scoped to the relays that use it. A relay with any relay-prefixed notifier var gets its own notifier.
- A failed import writes no marker, so it runs again once the env is fixed.
- After the import, notifier env vars are ignored and a startup warning names them.
- With the flag on, the CLI's pre-deploy check (`_pre_sync_hook` in `cli/__init__.py`) does not block on the notifier env vars, because env is no longer the source once the store is seeded. It dry-runs the same import (`records_from_env`, which writes nothing) and prints a warning when it would fail, since the relay still imports from env on its first boot and will not start if that fails. The CLI cannot tell whether the remote store is already seeded, so this is a warning, not an error.

### Live reload

- On every change the API builds the new notifier instances, validates all of them, then assigns a **new** list to `relay.notifiers`. It never mutates the list in place.
- A poll cycle already in progress keeps the list it started with. The next cycle and the next listener send see the new one.

### Deliveries db

Implemented in the first part of phase 2, in `services/relay_core/deliveries/`. Rules for working on it are in [services/relay_core/CLAUDE.md](../services/relay_core/CLAUDE.md); operator-facing behaviour is in the README's "Delivery records and retries".

- `store.py` — SQLite, one row per `(delivery_id, notifier_id)`. `recorder.py` — what `notify()` writes while it dispatches. `retries.py` — the worker. `settings.py` — env getters.
- `notify()` takes `record_deliveries` and `paused_notifiers`. Only the two call sites that mark fills afterwards pass them (`poll_once`'s main send and the listener's `_send_and_mark`), from `BrokerRelay.records_deliveries` and `BrokerRelay.paused_notifiers`, which the registry and `apply_notifiers()` set.
- A `delivered` row is committed right after each send; a `retrying` row (with the payload) is committed before `notify()` returns, which is before the fills are marked.
- The worker is one task started by `main.py`. Each cycle runs in one worker thread with its own connections, so two attempts at the same row never overlap. Its updates only touch rows still in `retrying`.
- `GET /notifiers` adds `deliverySummaries`: per notifier, the last state and time, the number of deliveries waiting for a retry, and the number the relay gave up on in the last 24 hours.

### Auth

- `CONSOLE_PASSWORD` is read by a single getter that fails fast when the flag is on and the value is empty. The login handler rejects an empty configured password before any comparison, for the same reason the token middleware does.
- Sessions are server-side rows with a random token, stored hashed, with an expiry.
- Cookie: `HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/console`.
- Login attempts are rate limited. Comparison uses `hmac.compare_digest`.
- `CONSOLE_PASSWORD` is conditional, so it cannot go into `required_env`. Validate it in `_pre_sync_hook` when the flag is on.

### API

Implemented in phase 0. All under `/console/api`, all returning structured JSON errors. Usage and a `curl` example are in the README's Web Console section.

| Method and path             | Purpose                                                                                  |
| --------------------------- | ---------------------------------------------------------------------------------------- |
| `POST /session`             | Log in                                                                                   |
| `GET /session`              | Check the current session                                                                |
| `DELETE /session`           | Log out                                                                                  |
| `GET /notifiers`            | List notifiers, without secrets, with each one's delivery summary (phase 2)              |
| `POST /notifiers`           | Create a notifier                                                                        |
| `GET /notifiers/{id}`       | Read one notifier                                                                        |
| `PATCH /notifiers/{id}`     | Update; an omitted secret is kept, an explicit null clears it                            |
| `DELETE /notifiers/{id}`    | Delete a notifier                                                                        |
| `POST /notifiers/test`      | Send a test with unsaved values                                                          |
| `POST /notifiers/{id}/test` | Send a test with the saved values; an optional body is a patch applied for the test only |
| `GET /relays`               | Relay names, for the scope selector                                                      |

Request and response models are registered in `SCHEMA_MODELS` so `make types` exports them to `types/typescript/`, which the UI imports directly.

### Frontend

Implemented in phase 1, in `services/console/`. Rules for working on it are in [services/console/CLAUDE.md](../services/console/CLAUDE.md).

- Vite, React, TypeScript strict, Mantine, TanStack Query for server state, React Router for the drawer routes, Vitest and Testing Library for tests.
- API types come from the generated `ConsoleApi` namespace through a `tsconfig` path (`@relayport/types`). They are type-only imports, so nothing from `types/` is bundled.
- Local development: `make dev` runs the local stack with the console turned on by `.env.local`, restarts the backend when its source changes, and runs the Vite dev server with hot reload. `make console-dev` runs the Vite dev server alone, proxying `/console/api` to a backend (`API=`, default the local `relays` container).
- Tests run the whole app against an in-memory fake of the console API (`src/test/fakeApi.ts`) that enforces the rules the UI depends on: session, CSRF header, write-only secrets, patch semantics.

## Build and deploy

Implemented in phase 1. The droplet never runs Node.

1. `make sync LOCAL_FILES=1` and `make deploy` keep their guards (on `main`, clean tree) and their checks. `make typecheck`, `make lint` and `make test` now include the UI's.
2. As the last check, the CLI runs `npm ci` and `npm run build` in `services/console/`, producing a gitignored `dist/`. It stops with a clear message if `npm` is missing or a step fails. Nothing has been transferred or provisioned at that point.
3. The existing rsync is unchanged. It skips `dist/` and `node_modules/` because both are gitignored.
4. A second rsync ships `dist/` only.
5. `docker compose up --build` copies `dist/` into the console image. That "build" is a file copy.

Notes:

- **The bundle must be shipped on every file-syncing deploy.** The main rsync uses `--delete`, and whether it removes the previous `dist/` on the droplet depends on the rsync implementation: macOS's `openrsync` removes it (checked), because the `.gitignore` filter rules are not applied on the receiving side. `.deployed-sha` survives only because it has its own `--exclude`. An earlier version of this plan assumed the bundle would survive; it does not.
- [cli/CLAUDE.md](../cli/CLAUDE.md) states that the project directory holds only source files. The shipped bundle is a second documented exception alongside `.deployed-sha`.
- Plain `make sync` (env files and restart only) does not rebuild or ship the bundle; the bundle is already in the image. If the `console` image does not exist yet (the flag was just turned on), Compose builds it from the `dist/` an earlier file-syncing deploy left on the droplet.
- The console container does not run when the flag is off: it sits behind the `console` Compose profile, which `_compose_profiles()` in `cli/__init__.py` activates. Turning the flag off afterwards stops the API at once, but `docker compose up` does not remove a container whose profile is no longer active; `docker compose rm -sf console` does.
- **Sibling project.** The hook changed `cli/core/sync.py` and `CoreConfig`. The same change is mirrored in `ibkr_bridge`, where it is unused.
- CI lints, typechecks, tests and builds the bundle. It does not deploy, and it does not build the image.

### First rollout to a droplet

**Done on 2026-12-21.** The project owner ran the three steps below and reported that the deploy worked as expected, then turned the flag back off with `make sync`. The steps are kept as the procedure for any other droplet. The deploy guards require `main` with a clean tree, so the rollout starts after the phase 1 pull request is merged. It is split into three steps so that each part is tested on its own.

1. **Before merging, run `make dev` locally.** The `.env.local` template keeps relays disconnected, sends every webhook to the local debug inbox and turns alert emails off, so this has no outside effect. Sign in and go through the notifiers flow once.
2. **Merge, then deploy with the console still off.** Leave `WEB_CONSOLE_ENABLED` unset in `.env` and run `make sync LOCAL_FILES=1`. This exercises the local bundle build and the second rsync while the relay behaves exactly as before. The post-deploy sanity check should list the same containers as before the deploy.
3. **Turn the console on.** In shared mode, first make sure the host project's Caddy imports `console.caddy`; without it `/console/` is not routed. Set `WEB_CONSOLE_ENABLED=true` and `CONSOLE_PASSWORD` in `.env`, then run `make sync` (it validates the password; `make deploy` does not). On that boot the relay imports the env notifiers into the store, and the store wins from then on. Open `https://trade.example.com/console/`, sign in, confirm the imported notifiers are listed, and send a test delivery. Check the layout on a phone.

Rolling back:

- **After step 2:** nothing to undo. The bundle on the droplet is not used while the flag is off.
- **After step 3:** turn the flag off and run `make sync`. Notifiers are read from the env vars again. The API stops at once; the console container keeps serving its static page until `docker compose rm -sf console` is run on the droplet. The store is kept on the `relay-config` volume, so turning the flag back on does not import the env notifiers a second time: the notifiers already in the store are used.

## UX guidelines

From a UX consultation on operational dashboards. The operator opens the console for three reasons: to set something up, after an alert email (possibly on a phone), and to check that a trade went through.

### Layout

Order the page by urgency, not by setup: status first, then what needs attention, then activity, then configuration.

```
+--------------------------------------------------------------------------+
| RelayPort                                Updated 8s ago [↻]   [Log out]  |
+--------------------------------------------------------------------------+
| ● All systems normal · last trade 2h ago        (red, with one action,   |
+--------------------------------------------------------------------------+   when something needs you)
| RELAYS 2/2 healthy | NOTIFIERS 2/3 healthy | TRADES 24h: 14 | ALERTS 0   |
+--------------------------------------------------------------------------+
| Alerts                                                    [View history] |
+--------------------------------------------------------------------------+
| Recent trades                                                            |
+------------------------------------+-------------------------------------+
| Relays                  [+ Add]    | Notifiers                [+ Add]    |
+------------------------------------+-------------------------------------+
```

Phase 1 shows only the header, one notifiers tile and the notifiers table at full width (the "Last delivery" column was added with the deliveries db, in the first part of phase 2):

```
+--------------------------------------------------------------------------+
| RelayPort                                Updated 8s ago [↻]   [Log out]  |
+--------------------------------------------------------------------------+
| NOTIFIERS  2 configured                                                  |
+--------------------------------------------------------------------------+
| Notifiers                                             [+ Add notifier]   |
|  Name         Type      Destination       Scope   Last delivery   On     |
|  Prod hook    Webhook   api.example.com   All     none yet       [⏻] [⋮] |
+--------------------------------------------------------------------------+
```

- No "coming soon" placeholders. One complete section looks finished; greyed-out stubs look broken.
- Later phases add sections above the notifiers table, which then moves into the half-width column. Build it to work at about 560 px from the start.
- On a phone: one column in the same order, table rows become stacked cards, drawers go full-screen.

### Forms and details

- Every form and detail is a **right-hand drawer with its own route** (`/console/notifiers/:id`), so alert emails can deep-link and Back closes it. Modals are for confirmations only.
- Adding a notifier starts with a type picker (two radio cards), then name, scope and the type's fields.
- **Write-only secrets.** Edit shows "Signing secret: set · ends …a3f9 · Replace". Never pre-fill dots in an editable field, because a blank then cannot be told apart from "keep".
- **Test-send** works on the current, unsaved values and reports inline in the drawer with the real outcome ("Delivered: HTTP 200, 412 ms"). It can take up to 30 s, so show progress. Saving does not depend on a passing test.
- Server validation errors map onto their fields. Errors that belong to no field go in an inline alert at the top of the drawer, never in a toast.
- Deleting the last enabled notifier states the consequence (trades are marked processed and never sent) and offers "Pause instead".

### Status and colour

| Object   | States                                         |
| -------- | ---------------------------------------------- |
| Notifier | Healthy · Failing · No deliveries yet · Paused |
| Poller   | OK · Failing since · Paused, needs action      |
| Listener | Connected · Disconnected since · Off           |
| Delivery | Delivered · Retrying · Failed · Skipped        |
| Alert    | Needs action · Problem · Recovered             |

- Grey is the default. Green appears only as small dots. Yellow means degraded and retrying by itself. Red means "needs you" or "data lost".
- Every colour is paired with an icon and a word.
- Buy and Sell are neutral badges; trader green and red would collide with status red.
- Until delivery history exists, the "Last delivery" column says "No deliveries recorded yet". It never shows a green tick it cannot back up.

### Freshness

- Poll every 15–30 s, pause when the tab is hidden, and never refetch over an open form.
- Show "Updated N s ago" with a refresh button.
- After two failed fetches, show a persistent banner and grey out every status dot. A stale green dot is a lie.

## Phases

### Phase 0 — Backend foundations

**Implemented.** Code: `services/relay_core/console/` plus the notifier refactor in `services/relay_core/notifier/`. No UI. Everything here is exercised with `curl` and tests.

- Typed notifier configs and the env builder (see "Notifier refactor").
- Config store, the one-time import, and live reload.
- Session auth.
- The notifier, test-send and relay-name endpoints.
- Models exported through `make types`.
- Unit tests next to each module, plus E2E coverage of the new endpoints.

Done when: with the flag off, existing behaviour and tests are unchanged; with the flag on, a `curl` change to a notifier redirects the next trade without a restart.

### Phase 1 — Console shell and notifiers UI

**Implemented.** Code: `services/console/` (UI, image), `infra/caddy/sites/console.caddy`, the `console` service in `docker-compose.yml`, and the build-and-ship hook in `cli/`.

- `services/console/` and its Dockerfile.
- Compose service, Caddy snippet, and the routed-service checklist (see "Repo checklist").
- The CLI build-and-ship hook, mirrored in `ibkr_bridge`.
- Login screen, header-only shell, notifiers table, and the drawer with add / edit / delete / enable / test-send for Webhook.

Done when: an operator can log in on the public domain and manage webhook notifiers end to end, on desktop and on a phone.

How it was checked: unit and flow tests (Vitest), the E2E suite, and a headless-browser run of the whole flow (sign in, add with a test delivery, edit, pause, delete, log out, at desktop and phone widths) against the real image behind a real Caddy loaded with the repo's snippets. A deploy to a droplet was not part of those checks; the project owner did it on 2026-12-21 with the steps in "First rollout to a droplet" under "Build and deploy", and it worked as expected.

### Phase 2 — Deliveries db and Google Sheet notifier

**Part 1, the deliveries db: implemented** on the `console-deliveries-db` branch (committed and pushed on 2026-12-23; not merged or deployed). Code: `services/relay_core/deliveries/`, the recording in `services/relay_core/notifier/__init__.py`, and the "Last delivery" column in `services/console/src/notifiers/`.

- A per-notifier delivery record (delivery id, notifier, state, attempts, error, time).
- Per-notifier retries built on that record: a retry goes only to the notifier that failed.
- The "Last delivery" column in the notifiers table.

Decisions are in "Chosen during phase 2, part 1"; the design is under "Deliveries db" in "Architecture".

What was checked:

- `make lint`, `make typecheck` and `make test` pass (1429 Python tests, 95 UI tests). The new tests cover the store, the recording in `notify()`, the retry worker, both engines against a real dedup database and a real deliveries db file, the console API and the UI column.
- Type safety was checked by breaking it: mypy rejected a `skipped` state where the API allows only sent states, and `tsc` rejected a list response without `deliverySummaries`.
- The E2E suite passes (14 passed; the 2 listener tests are skipped as usual, they need a running `ibkr_bridge`). Three tests were added: the deliveries db file opens on its volume inside the container; the fake-fill route needs the API token; and a real partial failure (below).
- **A real partial failure, end to end**, as an E2E test: a made-up fill is sent through the relay's dispatch path with two notifiers, one of which the debug inbox rejects with 503. The healthy one receives the trade (a sell, with its negative volume), the other is recorded as `retrying`, the fill is marked, and sending it again is dropped by dedup. This uses the development tooling described under "Trying it by hand" below.
- A live walk-through in the E2E stack, by script: fail with 503, remove the failing header in the console, and the pending retry delivered with the new settings; then every notifier failing (`502`, fill unmarked, row `failed`), and the same fill sent again with one notifier answering 400 (recorded as lost, no retry).
- One live run in the E2E stack: a `retrying` row was inserted for a notifier created through the API; the running worker delivered it to the debug inbox within its 30-second check, with the same `deliveryId` and a sell's negative volume intact, and the API summary went from `retrying` to `delivered`.
- A deliveries db file created with the schema of an earlier build of this branch was migrated in the container (the column now named `is_resent_by_engine`).
- **By hand in a browser, on the local stack** (2026-12-23, with `make fake-fill`): the fail, fix, retry sequence and a delivery whose retries ran out; the "Last delivery" column showed the right status each time. Its layout was looked at at desktop and phone widths.

What was not checked:

- **No fill from a real broker.** The end-to-end checks use made-up fills, which enter at the listener's dispatch step. The poller path with the deliveries db on is covered by unit tests only (real SQLite files, mocked sends).
- **Retries running out, live.** Giving up after the last retry and its alert email are covered by unit tests with an injected clock, not by a live run.
- **Not deployed to a droplet.** The existing `relay-config` volume is reused, so no infrastructure change is expected.
- **The default retry schedule was not run in real time.** The delays are tested with an injected clock; the live run waited for one 60-second retry.
- **Two relay processes on one deliveries db** (a restart overlapping the previous process) were not tested. Updates are guarded on the row still being `retrying`, but a send in flight in the old process can be repeated by the new one.

Trying it by hand (added with part 1, development only; usage is in the README's "Trying notifiers with fake fills"):

- `make fake-fill` sends a made-up fill through the listener's real dispatch path. Its route, `POST /relays/{relay}/fake-fill`, is registered only while `DEBUG_WEBHOOK_PATH` is set.
- `FAKE_FILL_RELAYS` loads a relay without its broker adapter, so the local stack has a relay to send through while `RELAYS` stays empty. The `.env.local` template sets it.
- The debug inbox rejects a request that carries an `X-Debug-Respond-Status` header, which a webhook notifier can send as its custom header. That is how one notifier is made to fail while the others succeed.

**Part 2, the Google Sheet notifier: not started.** What it does is decided (see "Google Sheet notifier" under "Decisions"); how it is built is not (see "Open questions"). Adding a second notifier type also adds the type picker left out in phase 1.

### Phase 3 — Trades history

- Table of the latest trades and a detail drawer reading the deliveries db, with one outcome per notifier.
- A "Resend" action per delivery, with a confirmation when the delivery already succeeded.
- Account identifiers masked by default.

### Phase 4 — Alerts history

- Persist what `send_alert` emits, including alerts suppressed by the cooldown.
- List grouped by alert key, with a detail drawer and deep links from alert emails.
- Show whether alert email is configured at all, so "no alerts" cannot be mistaken for "alerting works".

### Phase 5 — Relays

- Read-only status first: poller and listener health per relay.
- Then add / edit / delete. Relay settings are read through env getters and the engines start once at boot, so the first version applies changes with a controlled restart ("Save and restart"), not a live reload.
- Broker credentials move into the store here. Revisit encryption at rest before this ships.
- First-time import is not designed. The natural choice is the notifier rule: import relays from env once, after which the store wins over `RELAYS` and the broker env vars.
- The local stack needs a new off switch in the same change (`FAKE_FILL_RELAYS`, added in phase 2, already loads a relay with no poller and no listener and may be the model for it). Today `RELAYS=` in the `.env.local` template is what keeps a fresh local stack from polling real broker accounts; once the store wins over env, that line stops working. The switch must keep stored relays from starting (no polling, no listener) while the API and console still run, and the template (`env_examples/env.local`) must set it.

## Open questions

- **Google sign-in: whose OAuth client.** A sign-in flow needs an OAuth client registered with Google. On a self-hosted relay the operator most likely creates their own in Google Cloud and gives the console its id and secret; the redirect address is on the operator's domain. Not designed. Also open: which scope gives access to the one selected file only (Google's file picker with the per-file Drive scope is the candidate), and where the refresh token is stored (plaintext SQLite, like the other secrets, unless decided otherwise).
- **Google sign-in and the Content-Security-Policy.** The console page allows only its own origin. A Google file picker loads scripts and frames from Google, so the policy has to be widened for it, or the flow done by redirect only. Not designed.
- **Where the operator's JavaScript runs.** The relay is Python. Running the mapping code at delivery time needs a JavaScript engine in the relay container, with limits on time and memory and no access to the network, files or environment. Anyone who gets the console password could otherwise run code on the droplet. Engine, limits and how a preview of the result is shown in the form: not designed. Also open: what happens to a trade when the code throws or returns something that is not an array.
- **Google Sheet duplicate row after a lost response.** A write that reached Google but whose response was lost is retried and written twice. The notifier does not deduplicate (decided), and per-notifier retries do not cover this case. Deferred by the project owner on 2026-12-21 as too rare to design for now.
- **A re-send that picked up other fills can reach a notifier twice.** A notifier that already has a delivery is skipped only when the re-sent payload has the same `deliveryId`. After a crash or a failed mark, the listener or the poller can rebuild the payload with more fills; that is a new delivery, and the notifier that already has the earlier trades is sent them again. A webhook receiver deduplicating on `deliveryId` does not catch it either (the README's "known gap"). For the Google Sheet notifier this is a duplicate row. Closing it needs a record per fill or per trade, not per payload. Not designed.
- **`failed` rows left behind by a re-send.** When every notifier fails and the next attempt carries other fills, the first delivery's rows stay `failed` (`is_resent_by_engine` set) although their trades were delivered. They are not counted as lost, but phase 3 must show them as failed attempts, not as lost trades.
- **Fills the listener drops are not counted as lost deliveries.** When every notifier fails and the listener runs out of retries, it drops the fills and emails, as before. The deliveries db row stays `failed` with `is_resent_by_engine` set, so the console shows "Failing" but does not count the loss. The poller may still deliver those fills later.
- **No way to resend from the console yet.** A delivery that ended as `failed` (a 4xx, or the retries ran out) can only be recovered outside the console until phase 3 adds "Resend". The payload is no longer stored at that point, so phase 3 has to decide where trade content is kept and for how long. **To discuss:** a hand test on 2026-12-23 hit this directly (the retries ran out seconds before the notifier was fixed, and nothing in the console could send the payload again). Points to settle: whether "Resend" should come before phase 3; whether a `failed` row keeps its payload, and for how long (today trade content is at rest only while a row is `retrying`); whether a resend reuses the same `deliveryId`; and whether fixing a notifier should offer to resend what it missed.
- **"No deliveries yet" can be untrue.** Delivery records are pruned after `DELIVERY_RETENTION_DAYS` (30 by default), and the summary is built from the rows that remain. A notifier whose last delivery is older than that shows "No deliveries yet / Nothing has been sent to it yet", as if it had never been used. Found by reading `prune()` and `count_deliveries_by_notifier()` during the wording review of 2026-12-23; not reproduced. Options: word it for what is known ("No deliveries on record"), or keep a last-delivery time per notifier that pruning does not remove.
- **Retried payloads arrive out of order.** A payload retried hours later lands after newer ones. Acceptable for a webhook; for the Google Sheet notifier it means rows out of time order. Not designed.
- **A 4xx is never retried.** For a webhook that is the existing rule. For Google, a `401`/`403` from an expired grant or a `429` rate limit is fixable and would deserve a retry. Decide with the Google Sheet notifier, which must also raise an `httpx.HTTPError` for the failures it wants retried.
- **The "delivery failed, no more retries" alert is throttled per notifier.** Several lost deliveries within `ALERT_COOLDOWN_MINUTES` produce one email; the others are only in the logs and the deliveries db.
- **A retry in flight when the relay stops is sent again.** The row is still `retrying` after a restart. If the first send had reached the receiver, it gets the payload twice (same `deliveryId`). Same class as the lost-response case below.
- **Deliveries db down during a partial failure.** If the retry cannot be stored, the fills stay unmarked and the engine re-sends them, so the notifier that succeeded gets the payload again on every attempt while the deliveries db stays unreadable. Chosen over losing the failed notifier's delivery.
- **Shared-mode routing on a real host.** `/console/api/*` winning over `/console/*` was confirmed with a real Caddy and the repo's own Caddyfile (the adapted config orders the API route first). It has not been run inside another project's Caddy, where the snippet is imported next to that project's routes. Check on the first shared deploy.
- **The fake-fill route and a future non-webhook notifier.** The route exists only while `DEBUG_WEBHOOK_PATH` is set, because that setting sends every webhook to the debug inbox. A Google Sheet notifier is not a webhook, so a made-up trade would be written to a real sheet unless the debug setting covers it too. Decide with the Google Sheet notifier.
- **No Caddy or browser in CI.** The routing and the browser run above were done by hand. The E2E stack still has no Caddy and no console container.
- **Flag turned off.** The `console` container keeps serving the static UI until it is removed by hand (see "Build and deploy"). The CLI could remove it; not done.
- **`make deploy` does not validate the console env.** `_pre_sync_hook` (which checks `CONSOLE_PASSWORD`) runs on `make sync` only. A first `make deploy` with the flag on and no password starts a relay that exits at boot.
- **Session expiry under an open form.** A `401` on save sends the operator to the login and the unsaved form is lost. Acceptable with a 24-hour session; revisit if forms grow.
- **Test payload type.** A test delivery reuses the trades payload with no trades and a marker in `errors`. A dedicated `type: "test"` payload would be cleaner, but it changes the public webhook contract that receivers parse. Not decided.
- **Login throttle is in memory.** A relay restart clears it. Acceptable for one operator; revisit if the console ever gets more users.
- **httpx logs full request URLs.** The `httpx` logger writes each request's URL at INFO, so a webhook URL that embeds a token reaches the container logs. This predates the console, but the console makes it easier to add such destinations. Not addressed.
- **Version display.** Stamping the bundle with the commit SHA would let the console show its version and detect a UI and API mismatch. Not decided.

## Repo checklist

Rules from the instruction files that this work triggers.

- **New routed service** — Caddy snippet, `route_prefixes`, `service_map` and the conditional password check, all in one commit (the `add-caddy-route` skill).
- **New Python package** — add it to `pyproject.toml` (`testpaths`, `ruff.src`, `known-first-party`) and to the Makefile `lint` and `typecheck` targets. A package inside `services/relay_core/` is covered automatically.
- **New runtime data** — a named volume in `docker-compose.yml`; never a path inside the project directory.
- **`.dockerignore`** — it is an allowlist, so the new service and its `dist/` need entries.
- **Env vars** — one typed getter each, failing fast on bad values; templates in `env_examples/`.
- **Types** — register the new models and run `make types`.
- **Compose or Caddy changes** — run the E2E suite.
- **Docs** — README (new env vars, Makefile targets, endpoints), `ARCHITECTURE.md`, a new `services/console/CLAUDE.md` with its Copilot mirror, and the updated `cli/CLAUDE.md` with its mirror.
- **CI** — add the UI lint, typecheck, test and build steps.
