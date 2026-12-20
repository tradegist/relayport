# Web console — implementation plan

Status: **phase 0 implemented** (backend foundations, behind `WEB_CONSOLE_ENABLED`); phases 1–5 not started. Plan agreed 2026-12-20. This document is a self-contained handoff for whoever implements a phase. It records what was decided and what is still open, so none of it has to be re-derived.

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
- **A second notifier changes delivery semantics.** `notify()` lets fills be marked processed when any one backend succeeds. With a webhook plus a Google Sheet, a failed Sheet write is lost for good, with only an alert email. Per-notifier delivery tracking has to land with the Sheet notifier.
- **Zero notifiers means trades are marked and never sent.** `notify()` returns normally when the list is empty. Deleting the last notifier needs an explicit warning.
- **The `_2` notifier suffix is documented but never loaded.** `env_examples/env.relays` lists `IBKR_TARGET_WEBHOOK_URL_2`, but [registry.py](../services/relay_core/registry.py) calls `load_notifiers(prefix=...)` with no suffix. The import step can ignore suffixed notifier vars.

## Decisions

### Decided

Confirmed by the project owner on 2026-12-20. Treat these as settled.

| Topic | Decision | Consequence |
| --- | --- | --- |
| Stack | React, TypeScript and the Mantine UI library | A Node toolchain joins a Python repo |
| Placement | A new service in this repo | Follows the checklist for a new routed service |
| Exposure | Served on the public domain, behind a login | Auth is part of the first phase, not an add-on |
| Source of truth | A `WEB_CONSOLE_ENABLED` flag. When on, env-defined notifiers are imported into the store once; from then on the store wins on every boot | Notifier env vars are ignored after the import, with a startup warning |
| Flag off | Behaviour is exactly as today (env only) | Headless deployments are unaffected |
| Secrets at rest | Plaintext in SQLite for now | Same trust boundary as `.env` on the droplet; revisit in phase 5 |
| Bundle delivery | The CLI builds the UI bundle locally during deploy and ships only the built bundle | No `node_modules` and no Node build on the droplet |

Also confirmed by the project owner on 2026-12-20, after being put forward as recommendations:

| Topic | Proposal | Reason |
| --- | --- | --- |
| Where the API lives | Inside `relay_core`, not in a separate backend | Only that process can swap notifier instances live and run a real test-send |
| Public paths | `/console/*` for the UI and `/console/api/*` for the API | One route prefix; a session cookie can be scoped to `/console` |
| Auth | A `CONSOLE_PASSWORD` login issuing a server-side session cookie | No third-party dependency; `API_TOKEN` stays for machine calls |
| Config store | SQLite on a new named volume | Matches the dedup and meta stores; survives deploys |
| Console container | Stock `caddy:2-alpine` with the bundle copied into the image | UI and API swap in the same `docker compose up`; a missing bundle fails the build |
| Build hook | A generic hook on `CoreConfig`, called from `_sync_local_files` | One change covers `sync` and both deploy modes |
| Env-defined notifiers | Imported and then editable, not shown as read-only rows | The owner wants to edit and delete existing notifiers |
| Disabled notifier | Trades received while it is disabled are skipped, not queued | Simplest model; the UI must say so |

### Chosen during phase 0

Implementation choices made while building the backend. They are in the code; change them deliberately.

| Topic | Choice | Reason |
| --- | --- | --- |
| Session lifetime | 24 hours, `CONSOLE_SESSION_HOURS` (1–720) | Short enough for a console holding secrets; adjustable without a code change |
| Password | At least 12 characters, checked at boot | It is the only barrier in front of a public API |
| Login throttle | 5 attempts per client in 15 minutes, then `429` | In memory; keyed on the first `X-Forwarded-For` hop, which Caddy sets |
| CSRF | State-changing requests need an `X-RelayPort-Console` header | Holds even where `SameSite` is not enforced |
| Session binding | A session stores a fingerprint of the password | Changing `CONSOLE_PASSWORD` signs everyone out |
| Machine token | `API_TOKEN` is not accepted on console routes | One auth path; the bearer token keeps its current reach |
| Secret hint | Last 4 characters, only for secrets of 16+ characters | Enough to tell which secret is set without helping to guess it |
| Test payload | The normal trades payload with `data: []` and a marker in `errors` | A receiver that books trades has nothing to book; no contract change |
| Type export | New `ConsoleApi` TypeScript namespace; not in the Python types package | The console API is a UI contract, not the public webhook contract |
| Import scoping | A relay with any relay-prefixed notifier var gets its own notifier; the rest share the generic one | Mirrors how the registry resolves env today |
| Routing | No Caddy snippet yet | The API stays off the public internet until the UI ships in phase 1 |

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

### Auth

- `CONSOLE_PASSWORD` is read by a single getter that fails fast when the flag is on and the value is empty. The login handler rejects an empty configured password before any comparison, for the same reason the token middleware does.
- Sessions are server-side rows with a random token, stored hashed, with an expiry.
- Cookie: `HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/console`.
- Login attempts are rate limited. Comparison uses `hmac.compare_digest`.
- `CONSOLE_PASSWORD` is conditional, so it cannot go into `required_env`. Validate it in `_pre_sync_hook` when the flag is on.

### API

Implemented in phase 0. All under `/console/api`, all returning structured JSON errors. Usage and a `curl` example are in the README's Web Console section.

| Method and path | Purpose |
| --- | --- |
| `POST /session` | Log in |
| `GET /session` | Check the current session |
| `DELETE /session` | Log out |
| `GET /notifiers` | List notifiers, without secrets |
| `POST /notifiers` | Create a notifier |
| `GET /notifiers/{id}` | Read one notifier |
| `PATCH /notifiers/{id}` | Update; an omitted secret is kept, an explicit null clears it |
| `DELETE /notifiers/{id}` | Delete a notifier |
| `POST /notifiers/test` | Send a test with unsaved values |
| `POST /notifiers/{id}/test` | Send a test with the saved values; an optional body is a patch applied for the test only |
| `GET /relays` | Relay names, for the scope selector |

Request and response models are registered in `SCHEMA_MODELS` so `make types` exports them to `types/typescript/`, which the UI imports directly.

### Frontend

- Vite, React, TypeScript strict, Mantine, TanStack Query for server state, React Router for the drawer routes, Vitest and Testing Library for tests.
- The UX consultation reported Mantine v9.9.1 as current and that Mantine 9 requires React 19.2 or later. **Verify both when scaffolding**; they were read from mantine.dev by a sub-agent, not checked a second time.
- Local development: the Vite dev server proxies `/console/api` to the local `relays` container.

## Build and deploy

The droplet never runs Node.

1. `make sync LOCAL_FILES=1` and `make deploy` keep their guards (on `main`, clean tree) and their checks, which now include the UI's lint, typecheck and tests.
2. The CLI then runs `npm ci` and `npm run build` in `services/console/`, producing a gitignored `dist/`. It stops with a clear message if `npm` is missing.
3. The existing rsync is unchanged. It already skips `dist/` and `node_modules/` because both are gitignored.
4. A second rsync ships `dist/` only.
5. `docker compose up --build` copies `dist/` into the console image. That "build" is a file copy.

Notes:

- The main rsync uses `--delete` but does not remove the shipped bundle, because rsync does not delete excluded paths on the receiver. `.deployed-sha` survives the same way.
- [cli/CLAUDE.md](../cli/CLAUDE.md) states that the project directory holds only source files. The shipped bundle becomes a second documented exception alongside `.deployed-sha`.
- Plain `make sync` (env files and restart only) does not rebuild or ship the bundle; the bundle is already in the image.
- The console container should not run when the flag is off. The debug service already does this through a replica count set in `_compose_env()`.
- **Sibling project.** The hook changes `cli/core/sync.py` and `CoreConfig`, so the same change must be mirrored in `ibkr_bridge`, where it stays unused.
- CI builds the bundle to prove it compiles. It does not deploy.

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

Phase 1 shows only the header, one notifiers tile and the notifiers table at full width:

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

| Object | States |
| --- | --- |
| Notifier | Healthy · Failing · No deliveries yet · Paused |
| Poller | OK · Failing since · Paused, needs action |
| Listener | Connected · Disconnected since · Off |
| Delivery | Delivered · Retrying · Failed · Skipped |
| Alert | Needs action · Problem · Recovered |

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

- Scaffold `services/console/` and its Dockerfile.
- Compose service, Caddy snippet, and the routed-service checklist (see "Repo checklist").
- The CLI build-and-ship hook, mirrored in `ibkr_bridge`.
- Login screen, header-only shell, notifiers table, and the drawer with add / edit / delete / enable / test-send for Webhook.

Done when: an operator can log in on the public domain and manage webhook notifiers end to end, on desktop and on a phone.

### Phase 2 — Delivery ledger and Google Sheet notifier

- A per-notifier delivery record (delivery id, notifier, state, attempts, error, time). This comes first: it is what makes a second notifier trustworthy.
- The Google Sheet backend and its form. Design to be discussed; see "Open questions".

### Phase 3 — Trades history

- Table of the latest trades and a detail drawer reading the ledger, with one outcome per notifier.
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

## Open questions

- **Google Sheet authentication.** A service-account key (the operator shares the sheet with the account's email) is simpler for a self-hosted single operator than an OAuth flow. Not decided.
- **Google Sheet idempotency.** Appending is not idempotent, so a retry after a lost response writes a duplicate row. The row probably needs the delivery id or exec ids as a key. Not designed.
- **Retry model for one failed notifier.** Today a retry re-sends to every notifier. The ledger makes per-notifier retries possible; the exact policy is not designed.
- **Disabled-notifier semantics.** "Skipped, not queued" is proposed, not confirmed.
- **Caddy `handle` ordering.** `/console/api/*` must win over `/console/*`, including in shared mode where another project's Caddy imports the snippet. Believed to work through Caddy's path-specificity sorting, but not tested. The E2E stack has no Caddy, so this needs a check on the first deploy.
- **Test payload type.** A test delivery reuses the trades payload with no trades and a marker in `errors`. A dedicated `type: "test"` payload would be cleaner, but it changes the public webhook contract that receivers parse. Not decided.
- **Login throttle is in memory.** A relay restart clears it. Acceptable for one operator; revisit if the console ever gets more users.
- **Safari and local development.** The session cookie is always `Secure`. Chrome and Firefox accept that on `http://localhost`; Safari does not. Phase 1 needs a decision for local UI development (an HTTPS dev proxy, or a dev-only switch).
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
