# Web console — implementation plan

Status: **phases 0 and 1 implemented** (backend foundations, then the console shell and notifiers UI, all behind `WEB_CONSOLE_ENABLED`), and **the first part of phase 2 implemented** (the per-notifier delivery records and their retries; merged in #74, not deployed yet). Phases 3–5 are not started. The multi-tenant design was agreed on 2026-12-24 and reviewed and amended on 2026-12-25. The **tenancy foundation is merged**, in three parts: users and sessions (#76), the relay id (#78), ownership and the store (#80). **Encryption of secrets is merged** (#84). None of the four is deployed. The next step is part 2 of phase 2, the **Google Sheet notifier: designed on 2026-12-26**. **The first four of its eight pull requests are merged**: room for a second type of notifier, with nothing visible changed (#85), the container that runs the user's code (#86), and Google accounts, on the API only (#92). The fourth, the latest trade and the preview, is merged (#94): its preview is the first thing that uses that container. **The fifth, the queue of trades to write, is built and not merged.** The eight are listed under "Phase 2". Plan agreed 2026-12-20. This document is a self-contained handoff for whoever implements a phase. It records what was decided and what is still open, so none of it has to be re-derived.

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
- **Notifiers are built from env vars only.** [notifier/\_\_init\_\_.py](../services/relay_core/notifier/__init__.py) reads `NOTIFIERS` with a relay prefix, and [the webhook notifier](../services/relay_core/notifier/webhook/notifier.py) read its own vars in the constructor (since phase 0 its constructor takes a typed config). The result is at most one webhook per relay.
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
| Secrets at rest | Plaintext in SQLite for now                                                                                                              | Replaced by encryption, implemented on 2026-12-26 (see "Chosen during encryption") |
| Bundle delivery | The CLI builds the UI bundle locally during deploy and ships only the built bundle                                                       | No `node_modules` and no Node build on the droplet                     |

Also confirmed by the project owner on 2026-12-20, after being put forward as recommendations:

| Topic                 | Proposal                                                        | Reason                                                                            |
| --------------------- | --------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| Where the API lives   | Inside `relay_core`, not in a separate backend                  | Only that process can swap notifier instances live and run a real test-send       |
| Public paths          | `/console/*` for the UI and `/console/api/*` for the API        | One route prefix; a session cookie can be scoped to `/console`                    |
| Auth                  | A `CONSOLE_PASSWORD` login issuing a server-side session cookie | No third-party dependency; `API_TOKEN` stays for machine calls                    |
| Console db            | SQLite on a new named volume                                    | Matches the dedup and meta stores; survives deploys                               |
| Console container     | Stock `caddy:2-alpine` with the bundle copied into the image    | UI and API swap in the same `docker compose up`; a missing bundle fails the build |
| Build hook            | A generic hook on `CoreConfig`, called from `_sync_local_files` | One change covers `sync` and both deploy modes                                    |
| Env-defined notifiers | Imported and then editable, not shown as read-only rows         | The owner wants to edit and delete existing notifiers                             |
| Disabled notifier     | Trades received while it is disabled are skipped, not queued    | Simplest model; the UI must say so                                                |

### Chosen during phase 0

Implementation choices made while building the backend. They are in the code; change them deliberately.

| Topic            | Choice                                                                                             | Reason                                                                                      |
| ---------------- | -------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| Session lifetime | 24 hours, `CONSOLE_SESSION_HOURS` (1–720)                                                          | Short enough for a console holding secrets; adjustable without a code change                |
| Password         | At least 12 characters, checked at boot. 15 since the tenancy foundation, part 1                   | It is the only barrier in front of a public API                                             |
| Login throttle   | 5 attempts per client in 15 minutes, then `429`                                                    | In memory; keyed on the first `X-Forwarded-For` hop, which Caddy sets                       |
| CSRF             | State-changing requests need an `X-RelayPort-Console` header                                       | Holds even where `SameSite` is not enforced                                                 |
| Session binding  | A session stores a fingerprint of the password. Replaced in the tenancy foundation, part 1         | Changing `CONSOLE_PASSWORD` signs everyone out                                              |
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
| npm lifecycle scripts     | Off (`ignore-scripts=true` in `services/console_ui/.npmrc`)                                                                            | No dependency needs one; a compromised package then cannot run code at install time                                                                                   |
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
| Storage                                 | Its own SQLite file, `/data/config/deliveries.db` (`deliveries.sqlite` since the tenancy foundation, part 3), on the existing `relay-config` volume (`DELIVERIES_DB_PATH`). Code in `relay_core/deliveries/`                                                                       | Keeps high-churn rows out of the file that holds secrets; no Compose change                                                                                                          |
| When active                             | Only with `WEB_CONSOLE_ENABLED` on                                                                                                                                                                                      | Rows are keyed on the store's notifier ids; env-built notifiers have none, and there is at most one per relay, so a partial failure cannot happen                                    |
| Record                                  | One row per payload (`deliveryId`) and notifier: state, attempts, last error, times, and a snapshot of the notifier's name                                                                                              | The `deliveryId` already exists, is content-derived and stays the same across retries                                                                                                |
| States                                  | `delivered`, `retrying`, `failed`, `skipped`                                                                                                                                                                            | Match the "Delivery" row of the status table under "UX guidelines"                                                                                                                   |
| Retention                               | 30 days (`DELIVERY_RETENTION_DAYS`), pruned at startup and daily; a `retrying` row is never pruned                                                                                                                      | Same as the fill audit log                                                                                                                                                           |
| Trade content                           | A payload is stored only while its row is `retrying`, and dropped when the row resolves. Two exceptions were added for the Google Sheet notifier: its queue, and the latest trade per relay and source                                                                                                                                 | Keeping it for every delivery puts account data in a second place; that decision belongs to phase 3, which needs it                                                                  |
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

Decided by the project owner on 2026-12-21, before any design work. These say what the notifier does; how it is built is under "Chosen for the Google Sheet notifier".

- **Authentication: a Google sign-in flow**, not a service-account key. After signing in, the operator selects one Google Sheets file from their Drive, and the notifier gets access to that file.
- **Layout: one row per trade**, not per fill.
- **Columns are defined by the operator in JavaScript.** The form shows the trade fields a notifier can send. The operator writes code that reads those fields, transforms them if needed (`const tick = ticker.toLowerCase()`) and returns an array (`return [tick, volume]`). Each element of the array is one cell, so that example writes rows of two columns.
- **No duplicate handling in the notifier.** Deduplication happens upstream. Once the notifier is called, it writes the row. This relies on per-notifier retries (next point).
- **Retries are per notifier.** When one notifier fails and the others succeed, only the failed one is retried. A notifier that already received a trade is not sent it again. Built in the first part of phase 2 (see "Deliveries db" under "Architecture"); the limits are listed under "Open questions".
- **Failures are handled like any other notifier's**: the error is logged, an alert email is sent when alerts are enabled, and the failure is stored so the console can show it, with a retention limit. The store is the deliveries db (built in the first part of phase 2).
- **The form asks for two things**: the file, chosen while connecting the Google account, and the sheet (tab) to write to, chosen from a dropdown listing the file's sheet names.

### Multi-tenancy

Decided by the project owner on 2026-12-24. The design was agreed the same day and is under "Tenancy design" below; nothing is built yet. The order of the work is under "Phases".

- **RelayPort becomes multi-tenant.** Several users share one deployment, and each sees and manages only their own relays, notifiers, deliveries, trades and alerts. Everything stored in SQLite today (notifiers, sessions, deliveries, dedup, watermarks) becomes owned by a user.
- **Anyone can register** and create an account. Registration is not limited to people the admin invites. Users are therefore untrusted: this needs email verification, password reset, per-user limits, and a sandbox that holds against hostile code.
- **An admin account comes first.** The console login becomes a user name and a password: a new `CONSOLE_USER` env var next to `CONSOLE_PASSWORD`.
- **A users section in the console**, visible to the admin only.
- **An authentication and authorization layer** replaces the single shared password.

Earlier decisions made for a single operator that this reopened. "Tenancy design" settles the first and the last, and "Chosen for the Google Sheet notifier" the two Google points:

- **Secrets in plaintext in SQLite** ("Decided" table). It was accepted because the database had the same trust boundary as the operator's own `.env`. That does not hold for other people's broker credentials and Google tokens.
- **The Google Sheet notifier's JavaScript columns.** The mapping code becomes untrusted code from strangers running in the relay. The sandbox is the main security question of that notifier.
- **Google sign-in.** One OAuth client owned by whoever hosts the deployment, with tokens stored per user, not one client created by each operator.
- **Phase 5.** Relays in the database become a precondition for registration: a user who cannot connect a broker has nothing to see.

### Tenancy design

Agreed by the project owner on 2026-12-24, topic by topic, and amended on 2026-12-25 after two independent reviews (see "Review of the tenancy design" below). Treat as settled. Nothing here is built yet; "Tenancy foundation" under "Phases" is the first part.

**Tenants and the admin**

- **The owner is a user.** There is no account layer that holds several users. `owner_id` is a random, permanent user id, never the email or user name. If shared accounts are needed later, each user gets an account with the same id and the owned rows stay as they are.
- **One admin**, the one defined by `CONSOLE_USER`. The console cannot promote anyone else. The admin is also a normal user with their own relays and notifiers.
- **The admin manages users and does not see their data.** They see the email, sign-up and last sign-in dates, the number of relays and notifiers, and whether each relay is healthy or failing and since when. They can disable, re-enable or delete a user, end their sessions and change their limits. **Disabling a user** ends their sessions, stops their relays (pollers and listeners) and ends their deliveries waiting for a retry, which are recorded as not delivered and are not sent later. Re-enabling starts the relays again; a poller continues from its watermark. They never see trades, payloads, alert text, notifier destinations, mapping code or credentials, not even as a hint, and cannot sign in as another user.
- This limits the console, not the host: anyone with root on the droplet can read everything. Do not promise users otherwise.

**Support log and support access**

- **A separate log per user, kept for 7 days**, not a filtered view of the server logs, which contain trade values and quoted input. Fixed fields only: time, relay id (never its free-text name), notifier id, component, event code, HTTP status or broker error code, attempt number, fill count. Never account data, symbols, volumes or prices.
- The page builds the message from the event code. An unexpected error shows its type and a reference to look up in the server logs.
- **The admin opens it only while the user allows it.** The user turns on "Allow support access" in their own settings. It lasts 72 hours, ends by itself, and the user can end it sooner. While it is on, the admin opens that user's log from the users section. The user sees when their log was viewed.
- This replaces the key that changed every 30 days, agreed on 2026-12-24: a key given once kept working until it changed. Even with access on, the log shows when the user trades and when their receivers fail, which is why it is opt-in.

**Ownership of data**

- **A relay has an `id`, an `owner_id`, a `broker` and a `name`.** The id is the key everywhere: dedup, watermarks, deliveries, notifier scope, in-memory maps, alert cooldowns. A webhook payload names both the broker (`broker`) and the relay (`relayId`); see "Chosen after part 2 (the payload names the relay)". One user can have several relays on the same broker.
- **Env relays keep their name as id** (`ibkr`, `kraken`). Existing dedup keys, watermarks, scopes and delivery rows stay valid, and turning the flag on or off never resends trades.
- **A generated relay id is made by the server**: fixed length, lowercase hex, never a broker name. Dedup reads a relay's rows with `LIKE 'relay:%'`, where `_` and `%` are wildcards, so an id must not contain them or `:`.
- **A delivery row is keyed by owner, relay id, delivery id and notifier.** Today the key has no relay, and the delivery id is derived from the broker, so two relays on the same broker account would share rows and the second would be skipped as already delivered. The recorder is given the relay id by `notify()`; it is the payload's `relayId`.
- **`owner_id` column** on notifiers, relays, deliveries, and later trades, alerts and the support log; `user_id` on sessions. **No column** on dedup rows, watermarks and the bridge cursor: they belong to the relay their key starts with. Exchange rates are global.
- **Dedup is per relay.** Two users connected to the same broker account both get every trade.
- **A notifier with no relay scope means all of its owner's relays.** Live reload and the retry worker both check that notifier and relay have the same owner.
- **A relay can have several pollers** (for example several Flex queries) and at most one listener. Each poller gets a permanent id that its watermark key uses, because today's key is the position in the list, which shifts when a poller is deleted. Env pollers keep their position as id; a generated poller id is never a number, so it cannot collide with a position.
- **Deleting a user or a relay removes its rows at once**, across every file, without waiting for retention. The order is fixed: record the deletion and the ids it covers, stop the relays and wait for their tasks, delete deliveries, dedup rows and watermarks, and the owner last. An interrupted deletion is finished from that record.
- **Nothing is ever purged as "rows whose relay is not in the list".** Dedup rows have no owner column, so a wrong or empty list would delete every user's dedup state and every relay would send its trades again. Only ids named in a deletion record are purged, and an id is never reused.

**Isolation in the store**

- **Code serving a user reaches owned tables only through a store object tied to that user** (`OwnedStore`), whose methods add the owner filter. The owner comes from the session, or, for engine code, from the running relay. It never comes from the URL or body, and `OwnerId` is its own type so that mypy rejects another id.
- **System work that needs every user's rows** (retry worker, startup, pruning) uses a separate module with names such as `list_due_retries_of_all_owners`. Console handlers may not import it. It only lists and claims rows; the work on each row goes through an `OwnedStore` tied to that row's owner.
- **Engine code acts for one owner without a session**, in four places: the startup load, `notify()`, live reload and the retry worker. Each relay's notifiers are built from its owner's store. The owner comparison lives inside the one function that decides whether a notifier applies to a relay, and `notify()` refuses to send when notifier and relay have different owners. Trades sent to another user's webhook is the worst leak this system can have.
- **Admin routes declare their role**, and admin handlers use a store that can only return the permitted counts and dates.
- Another user's id answers `404`, like an id that does not exist. `owner_id` is `NOT NULL`. A notifier's scope may only name relays of the same owner.
- **Tests:** every registered console route is tried with two users, and a route without such a case fails; every table is classified as owned or global; every SQL statement of the owned store must mention `owner_id`; a fill and its retry reach only the owner's notifiers, checked at each of the four engine places; a normal session gets `404` on every admin route. Remove a filter on purpose to prove the tests fail.
- SQLite has no per-row access rules, so this protection is in the code and its tests only.

**Authentication**

- **Env stays the source of the admin's login for good.** Each start updates the admin's row from `CONSOLE_USER` (default `admin`, no `@` allowed) and `CONSOLE_PASSWORD`; a new password ends the admin's sessions. Access to the droplet is then always enough to get back in.
- Users sign in with their email. An unknown user and a wrong password give the same message and take about the same time.
- **Passwords are hashed with Argon2id** (`argon2-cffi`), with explicit parameters: [OWASP's minimum](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html) of 19 MiB, 2 passes and 1 lane, measured on the droplet. The library's default profile is too heavy for one CPU, and login needs no session. One or two hashes run at once, in a worker thread, behind a short queue that answers `429` when full. Password length is capped. At start the env password is checked against the stored hash and hashed again only when it changed.
- **Every password has at least 15 characters**, the admin's `CONSOLE_PASSWORD` included ([NIST SP 800-63B-4](https://pages.nist.gov/800-63-4/sp800-63b.html) for a password used alone). Today's minimum is 12; the foundation raises it, so a shorter `CONSOLE_PASSWORD` must be replaced before that deploy or the relay will not start. A user's password is also refused when it is on a local list of known leaked passwords.
- **Two-factor sign-in is required for the admin before registration opens**, offered to users, and required for everyone before order placement exists. How it is built is open (see "Open questions").
- Sessions belong to a user and end when the password changes or the user is disabled or deleted. Each request checks that the user is still active. The admin-only path is checked in the middleware. Cookie, CSRF header and lifetime are unchanged.
- **Three login limits, in memory:** 5 failures in 15 minutes per client and user name; 20 in 15 minutes per client; 100 in an hour per user name. IPv6 clients are grouped by /64. The third limit lets an attacker block new sign-ins to one account, but not its existing sessions.
- **Two lockouts must be closed before registration opens.** The throttle refuses every new client once it tracks 4,096 keys, which blocks sign-in for everyone: it must drop its oldest entries instead. And 100 failures an hour on the admin's name would keep the admin out of the console, the only place a user can be disabled: a command on the droplet must disable a user and close registration without it.
- **The console gets its own host name before registration opens**, with nothing else served on it. Today `/console`, the relay API and, in shared mode, another project's pages are one origin, so a script flaw anywhere on it can act with a signed-in user's session; the cookie's `Path` is no barrier. The cookie becomes a `__Host-` cookie. This replaces "Public paths" in the "Decided" table for a deployment with registration on.

**Registration**

- **Email first.** The visitor enters an email, gets a single-use link valid for 24 hours, chooses a password, and only then does the user exist. There are no unverified users.
- **Password reset** uses a 1-hour link and ends all sessions. The admin has none.
- The page always gives the same answer; an address that already has an account is told so by email. Only a hash of the token is stored, using the link takes a click, and links are built from `SITE_DOMAIN`.
- **Email goes through Resend**, already used for alerts. The free plan allows [100 emails a day and 3,000 a month](https://resend.com/docs/knowledge-base/account-quotas-and-limits), and writing to strangers needs [a verified domain](https://resend.com/docs/knowledge-base/403-error-resend-dev-domain) (both read on 2026-12-24).
- **Limits:** 5 sign-up and reset requests per client and hour, 3 emails per address and day, 50 such emails a day in total.
- `CONSOLE_REGISTRATION_ENABLED`, off by default. The relay refuses to start when it is on without a Resend key and sender address, or together with `DEBUG_WEBHOOK_PATH`, which would mix users' trades in one inbox.
- **A CAPTCHA on sign-up and reset before registration opens**: [Cloudflare Turnstile](https://developers.cloudflare.com/turnstile/plans/), which has a free plan and does not need hosting behind Cloudflare. The token is checked on the server, and the Content-Security-Policy is widened for it. This replaces "no CAPTCHA at first", agreed on 2026-12-24: the email limits are small enough for one person to use up.
- **The shared limits must not let one person block the others.** Fifty sign-up requests use the day's emails and stop every password reset, and fifty throwaway mailboxes fill the user cap. To settle before registration opens; the review proposes a reset budget that sign-up cannot use, and expiring accounts that never connect a relay.

**Secrets at rest**

- **The relay encrypts secrets before storing them**: AES-256-GCM (`cryptography`), with a fresh random nonce for every encryption. The key is required when the console is on, and a missing or wrong key stops the start.
- **The key is given to the `relays` container only**, preferably as a mounted file read once. It does not go in the shared `.env`: the `market_data` container loads that file too.
- **Encrypted:** broker credentials, Google tokens, webhook secrets, header values and URLs, payloads waiting for a retry, and later stored trades (phase 3) and alert text (phase 4). **Hashed:** passwords, session tokens, email link tokens.
- **Book-trade dedup keys become a keyed hash.** Today they hold the account id, symbol, side, volume and price in clear in the dedup file. They are only compared for equality.
- Each value is tied to its owner, row and field, and records which key encrypted it. The key is changed by supplying the old and the new one for one start.
- The first start encrypts existing values, then removes the old plaintext: compacting is not enough, because it stays in the write-ahead file and in free pages. A checkpoint that truncates the write-ahead file and SQLite's `secure_delete` are needed too.
- That start also deletes the pre-migration files kept by the foundation. **From then on there is no way back to an older version.**
- It protects a copied database, a volume backup, or a bug that exposes rows. It does not protect against root on the droplet, control of the relay process, or a snapshot of the droplet, which holds both key and data. Losing the key loses every secret, so keep a copy away from the droplet and the backups.

**Many users in one process**

- **One process.** Today polling, sending, retries, alerts and every console request share Python's default pool: 5 threads on a 1-CPU droplet. The console gets its own pool.
- **Engine work is queued fairly per user**, in turn, with a time budget per dispatch and a shorter timeout for users' destinations than today's 40 seconds. Caps alone (2 polls and 4 sends per user, agreed on 2026-12-24) are not enough: a few users with slow receivers would still hold a whole pool. A send stays in the thread that marks the fills, as mark-after-notify requires, so polling and sending cannot be separate pools. Retries run per user instead of one by one. Poll starts are spread out after a restart.
- **Each relay is started and stopped on its own**, with its tasks kept in a registry by relay id. Today the tasks are created without a handle, so only a process restart can stop one, and that interrupts every user. Adding, changing, deleting and disabling all need this.
- **A user's bridge is hostile input.** The user controls every fill it sends, so volume is limited, not only the number of objects: fills and deliveries per relay and hour, rows per user in each file, the size of a listener message, the listener's buffers, and every in-memory map keyed by something a user sends. A relay over its limit is shown as throttled. The `relays` container gets log rotation and a memory limit, and users' relays are paused when the disk is nearly full, before writes fail for everyone.
- **A stored relay or notifier that cannot load is marked as broken and skipped.** Env relays still fail fast.
- **Starting limits:** 5 relays per user, 5 pollers per relay, 10 minutes minimum poll interval, 10 notifiers per user, 10 test deliveries per hour, 50 users in total, after which sign-up closes. These are guesses, not measurements.
- **Users' webhook and bridge URLs reach public addresses only**, enforced where the connection is opened: resolve once, refuse unless every address is public, connect to that exact address. A check on the URL alone is defeated by a host name that resolves differently the second time. Redirects are turned off on every outbound call (the bridge connection follows them today). Users' URLs are `https` and `wss` only, the deployment's own domain is refused, and the custom header cannot be `Host`, a forwarding or transfer header, or one the relay sets itself (it can replace the signature today). A firewall rule on the droplet drops container traffic to the cloud metadata address. Env relays are exempt: their bridge is legitimately internal.
- **With the console on, fill and trade values leave the server logs**, and the fill audit file covers env relays only.
- **Logs name a user's notifier or relay by id and a short reason only.** Today the notifier logs the exception text, which holds the full webhook URL and up to 500 characters chosen by the receiver; the alert email prints it too. The receiver's reply is shown only to the owner, with control characters removed.

**What stays global**

- **Alerts go to the owner of the relay**, at their sign-in email, and users can turn the emails off. The admin's own relays and problems with the deployment itself go to `ALERT_REPORT_EMAIL_TO`. The admin is not emailed about other users' failures.
- **Email limits:** 5 alert emails per user and day, 30 a day for all users. With the 50 for registration, 20 of Resend's free 100 are left for the admin's alerts. An alert that is not emailed is still recorded in the console.
- **The admin changes limits in the console, without a redeploy**: the email limits, the plan's daily total, the maximum number of users, the default per-user limits. They are stored in the database. The page warns when fewer than 20 emails a day are left for the admin.
- **Env keeps** the domain, API tokens, admin login, email service, registration switch, retention periods, delivery retry schedule, and the exchange-rate key and cache. The encryption key is a deployment setting too, given to the `relays` container only (see "Secrets at rest").
- **The database gets, in phase 5,** everything about a relay: credentials, bridge address, time zone, poll and listener settings, notify retries, outage alert delay. Exchange rates on or off and the base currency become per user.
- **`API_TOKEN` works for env relays only.** `make poll` does not change; another user's relay id answers `404`.

**Migration** (built, then removed on 2026-12-28: see "Removing the upgrade code")

- **Once, at startup, before anything else runs, and only with the flag on.** Create the admin, give existing notifiers and deliveries to the admin, remove old sessions. An interrupted migration continues at the next start, and a failed one stops the relay with a clear message.
- **Each database file carries a schema version** (`PRAGMA user_version`), and the relay refuses a file whose version it does not know. `owner_id` has no default, so the tables are rebuilt in one transaction: SQLite cannot add a `NOT NULL` column without a default, and a default would file a forgotten owner under the admin.
- **The migrated databases get new file names.** They are made from the old files with SQLite's backup API (a plain copy of a write-ahead database can miss recent writes), owner-only. The old files are left untouched and are the way back. An older version then cannot open the migrated data by mistake: it reads every row and treats "no scope" as "every relay", which after registration would send every user's trades to every user's notifiers.
- **Phase 5 imports env relays once**, owned by the admin, with their name as id. The store then wins, and a startup warning lists the ignored env vars.
- **Flag off:** no users, console files or encryption key, and the same dedup keys, webhooks, logs and routes as today. Other users' relays stop, their data is kept, and they resume when the flag is back on.
- Going back to an older version means running it on the old files and losing later console changes. The encryption pull request deletes those files.

### Review of the tenancy design

Two independent reviews were run on 2026-12-24 and 2026-12-25, one on multi-tenant architecture and one on security. Each read this plan and the code; neither ran the code or the tests.

**Verdict.** Neither found a blocker. Both consider the foundation pull request the right first step and safe to start with the additions now in its definition. The security review adds that registration was not safe to open on the plan as first written; what it found missing is now in "Tenancy design" and "Before registration opens".

**Decisions changed by the review**, agreed by the project owner on 2026-12-25:

| Was                                                  | Now                                                                             |
| ---------------------------------------------------- | ------------------------------------------------------------------------------- |
| A support key that changes every 30 days             | Support access the user turns on for 72 hours                                   |
| No CAPTCHA at first                                  | Cloudflare Turnstile before registration opens                                  |
| 12-character passwords                               | 15 for everyone; a list of leaked passwords for users                           |
| Two-factor sign-in left open                         | Required for the admin before registration, for everyone before order placement |
| The console at `/console` on the shared domain       | Its own host name before registration opens                                     |
| The relay id in phase 5                              | In the foundation pull request                                                  |
| The encryption key in `.env`                         | Given to the `relays` container only                                            |
| Separate thread pools and per-user caps              | A fair queue per user; sends stay in the thread that marks                      |
| A daily cleanup of rows without a relay              | A deletion record; only the ids it names are purged                             |
| Phase 5 restarts the process to apply a relay change | Each relay is started and stopped on its own                                    |

**Further recommendations from the reviews.** These were not discussed one by one. Take each up when its part is built.

- **Associated data** of an encrypted value also covers the table name and a format version.
- **Users' email addresses** encrypted at rest. Sign-in looks a user up by email, so this needs a keyed hash to search on.
- **The admin's password as an Argon2 hash in env**, in place of the plaintext password.
- **Login:** exempt a browser that already signed in successfully from the per-name limit; email the user on a password change or a new sign-in; ask for the password again before a sensitive action.
- **Client address:** have Caddy pass the client address in a header of its own that it always overwrites. The first `X-Forwarded-For` hop is only safe while Caddy trusts no proxy.
- **A limit on console API requests** per client and per user, in the middleware, before any thread or database work.
- **Email:** send from a background task, so that response time does not reveal whether an address exists; put the link's token in the URL fragment, so that it reaches no server log; keep at least one alert email a day for each user.
- **Test deliveries:** one at a time per user, and a pause on a notifier that keeps failing.
- **Console changes:** the lock and the rebuild of notifier lists are global today; make them per owner.
- **SQLite under load** (measured and put in order on 2026-12-26, see "Database: SQLite, its limits, and a move to Postgres"): write-ahead mode and a busy timeout on the meta database, which has neither; fewer bridge cursor writes (one per message today); a retry when marking finds the database busy, because a failed mark after a send means a duplicate; indexes that start with `owner_id`; a range instead of `LIKE` for a relay's rows.
- **Delivery summary:** filter by owner in SQL. Today it reads every row and filters afterwards.
- **"Env relay" needs a definition** once phase 5 imports them: three rules depend on it (`API_TOKEN` reach, failing fast, the audit file). If imported relays still fail fast, a bad admin credential keeps every user down.
- **Alert emails are written for the operator**: they print the raw error and commands to run on the droplet. A user needs different text, and `send_alert` needs the owner as an argument and in its cooldown key.
- **API responses** carry `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`.
- **Google sign-in:** tie the OAuth `state` to the session, or an attacker can attach their own Google account to someone else's notifier. A `SameSite=Strict` cookie is not sent on the redirect back from Google, so the return address must be a page that then calls the API.
- **Tell users to create read-only broker keys.** What a Kraken key may do is the user's choice.

**Not verified by the reviews:** whether IBKR's Flex lockout after repeated failures applies per source address (one user's bad token would then lock Flex for everyone on the droplet; test before phase 5); whether cloud metadata is reachable from the containers; the default parameters of `argon2-cffi` (checked on 2026-12-25 while building part 1 of the foundation: version 25.1.0 defaults to 64 MiB, 3 passes and 4 lanes, so the explicit parameters are needed); whether the droplet has log rotation or backups set up outside the repo.

### Chosen during the tenancy foundation, part 1 (users and sessions)

Implementation choices made while building it, on 2026-12-25. They are in the code; change them deliberately. Where one departs from a "Chosen during phase 0" row, this table is what the code does.

| Topic                    | Choice                                                                                                                                                                              | Reason                                                                                                                                                              |
| ------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Where users are stored   | A `users` table in the existing `console.db`, added in place. No new file name and no schema version yet                                                                            | Both come with `owner_id` in part 3. Its migration copies this file, so the admin and its id carry over                                                             |
| Sessions table           | Still named `sessions`, with a `user_id` column. A table that still has the old `password_fp` column is dropped when the store is opened, and everyone signs in again once          | Its rows hold a fingerprint of the shared password and belong to no user. Going back to an older build on the same file is not supported: nothing is deployed       |
| Code layout              | Three packages in `services/relay_core/`: `console/` (the HTTP side, one package per feature), `console_db/` (every SQL statement on `console.db`, one module per table) and the engine-side logic in `notifier/`. The UI folder is renamed `services/console_ui`. See "Where the code goes" under "Architecture" | Decided with the project owner on 2026-12-25: a flat `console/` put every feature's SQL in one `store.py` and every handler in one `routes.py`, and held code the engines need with no request involved |
| User id                  | 32 lowercase hex characters, random, typed `UserId`                                                                                                                                 | Permanent: it does not change with the name or the password, and `owner_id` will be this value                                                                      |
| Name of the login field  | "Sign-in name" in the code and the API (`sign_in_name`, `signInName`), "User name" on the page                                                                                      | The same column will hold an email address for every user but the admin                                                                                             |
| `CONSOLE_USER`           | Default `admin`; 1 to 64 characters; no `@`, no white space; stored and compared in lower case                                                                                      | A phone keyboard capitalises the first letter. The value is never echoed in an error, in case someone put an email address there                                    |
| When env is read         | At startup only: `sync_admin_from_env()` is the first step of `amain()`. Sign-in and the middleware read the users table                                                            | Before, every request read `CONSOLE_PASSWORD`. Env cannot change without a restart, so nothing is lost                                                              |
| A changed `CONSOLE_USER` | Keeps the admin's id, password hash and sessions                                                                                                                                    | Only a changed password ends sessions                                                                                                                               |
| Argon2id                 | `argon2-cffi` 25.1.0; 19 MiB, 2 passes, 1 lane, 16-byte salt, 32-byte hash. A hash made with other parameters is replaced at the next start without ending sessions                 | As agreed under "Authentication"                                                                                                                                    |
| Password length          | 15 to 256 characters, for `CONSOLE_PASSWORD` and for what the login accepts                                                                                                         | The cap bounds what an unauthenticated request can make the relay hash; the same cap on env keeps the admin from setting a password the login would refuse          |
| Password check queue     | 2 checks at once, 8 waiting, then `429` with `Retry-After: 5`. Checks run in Python's default thread pool                                                                           | The console's own pool comes with the fair queue. Two checks cannot starve the 5 threads the engines share                                                          |
| Unknown sign-in name     | One Argon2 hash is computed and thrown away; the answer is the same `401` as for a wrong password                                                                                   | Same message and about the same time, as agreed                                                                                                                     |
| Sign-in during a change  | The session row is inserted only while the user still has the hash the password was checked against                                                                                 | A sign-in that overlaps a password change cannot leave a session issued under the old password                                                                      |
| Deleted user             | No foreign key: the session check joins `users`, so a session without its user is never valid                                                                                       | SQLite enforces foreign keys per connection only when asked, and the table rebuild in part 3 is simpler without them                                                |
| Dates on a user          | `created_at`, `password_changed_at`, `last_sign_in_at`, in epoch seconds                                                                                                            | The users section needs the sign-up and last sign-in dates                                                                                                          |
| Session response         | Unchanged. It does not say who is signed in or whether they are the admin                                                                                                           | Nothing in the UI needs it before the users section                                                                                                                 |
| Login throttle           | Unchanged: 5 attempts per client in 15 minutes                                                                                                                                      | The two limits per user name come before registration opens                                                                                                         |

### Chosen during the tenancy foundation, part 2 (relay id)

Implementation choices made while building it, on 2026-12-25. They are in the code; change them deliberately. Rules for working with relay ids are in [services/relay_core/CLAUDE.md](../services/relay_core/CLAUDE.md) ("Relay ids").

| Topic                     | Choice                                                                                                                                                                                  | Reason                                                                                                                                                         |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The type                  | `RelayId`, a `NewType` over `str`, in `relay_core/relay_id.py`                                                                                                                          | mypy refuses a broker name, a label or another id where a relay id is expected. It is a core type: relays defined in env have one with the console off         |
| A relay's three fields    | `BrokerRelay.id`, `.broker` (the existing `RelayName`: `ibkr`, `kraken`) and `.name` (a label)                                                                                          | They were one string. Keys need the id, the payload and the adapter need the broker, people need the label                                                     |
| Env relays                | `env_relay_id(name)` returns the env name; the registry also uses it as broker and as name                                                                                              | Every key of an existing deployment is built from that name. Tests pin the literal keys                                                                        |
| Who assigns the id        | The registry: `build_relay(relay_id, notifiers)`. The adapter returns a relay with that id and its own broker                                                                           | An adapter needs the id while it builds its callbacks: the IBKR bridge cursor is read and written under it                                                     |
| Env getters               | `get_poll_interval`, `is_listener_enabled` and the others keep taking a `RelayName`                                                                                                     | They build an env prefix (`IBKR_`), which exists per env relay, not per id                                                                                     |
| Payload                   | Changed on 2026-12-26: see "Chosen after part 2 (the payload names the relay)"                                                                                                          | In part 2 itself the payload was left as it was                                                                                                                |
| Delivery rows             | The `relay` column receives the relay id, not the broker. `notify()` refuses to record a delivery when it is not given the id                                                           | The retry worker checks a notifier's scope against that column. The values are the same strings today; the key and the table rebuild are still part 3          |
| Notifier scope            | A list of relay ids. The API refuses an id that is not a running relay, except one the stored notifier is already scoped to                                                             | Before, the closed set of broker names was the check. A relay taken out of `RELAYS` for a while must not block saving the notifiers scoped to it               |
| Stored scopes             | Not checked against the running relays when read                                                                                                                                        | Before, a stored name outside the broker list made the row unreadable, which stops the relay at start                                                          |
| `GET /relays`             | Returns `id`, `broker` and `name` for each relay                                                                                                                                        | As planned: the scope contract changes once                                                                                                                    |
| Label in the UI           | A relay's name, or its broker's label ("IBKR") when the name equals the id. An id that no longer runs shows its broker's label when it is a broker name, the id otherwise               | An env relay has no label of its own. The list looks as it did                                                                                                 |
| Relay API paths           | `/relays/{relay_id}/poll/{n}` and `/relays/{relay_id}/fake-fill`                                                                                                                        | The path named a relay by the string that is now its id. `make poll RELAY=ibkr` is unchanged                                                                   |
| Logs and alert text       | Name a relay by its id                                                                                                                                                                  | Same text as before for env relays. Alert wording for users comes before registration                                                                          |
| Left for phase 5          | Generated ids and their format check (no `_`, `%` or `:`), poller ids                                                                                                                   | No relay has a generated id yet                                                                                                                                |

### Chosen after part 2 (the payload names the relay)

Decided with the project owner on 2026-12-26, the day after part 2. Part 2 left the webhook payload untouched: its `relay` field held the broker. That name no longer said what the field holds, and a receiver could not tell two relays on one broker apart. This is a breaking change to the public webhook contract, made while the project owner is the only user.

| Topic                  | Choice                                                                                                                                                  | Reason                                                                                                                                                                             |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Fields                 | `broker` (`ibkr`, `kraken`) replaces `relay`; `relayId` is new. For a relay defined in env both hold the same string                                    | One word for one thing. Keeping `relay` next to a new field would not have spared receivers: the schema refuses unknown fields, so adding one already breaks a strict receiver     |
| `deliveryId`           | Still a hash of the broker and the trades' identifiers. The relay id is not part of it, and tests pin literal values                                    | A relay that is deleted and created again gets a new id and sends its recent trades again. A payload holding the same trades as the first time keeps its id, so the receiver drops it |
| One copy per relay     | A receiver that wants it keys on `relayId` and `deliveryId` together                                                                                    | With the relay id inside the hash, a receiver could no longer choose to keep one copy per trade                                                                                    |
| Relay name             | Not in the payload                                                                                                                                      | It is a label that can change; a receiver must not key on it                                                                                                                       |
| Type of `relayId`      | A plain `str` in `notifier/models.py`, not `RelayId`                                                                                                    | The Python types package copies that file as it is and has no `relay_core.relay_id` to import                                                                                      |
| Test delivery          | Sent as the scoped relay (its broker and id), then as any running relay. With no relay running: the first known broker, with the id env would give it   | The contract requires both fields                                                                                                                                                  |
| `notify()`             | Keeps its `relay_id` argument                                                                                                                           | It takes any payload model, not only trades, and needs the id for alerts and the audit log                                                                                         |
| Retries already queued | A `retrying` row stored with the old fields no longer validates: the retry worker ends it as `failed` and does not send it                              | No deployment runs the console, so no conversion was written                                                                                                                       |
| Type packages          | TypeScript 0.4.0, Python 0.5.0                                                                                                                          | The contract changed                                                                                                                                                               |

### Chosen during the tenancy foundation, part 3 (ownership and the store)

Implementation choices made while building it, on 2026-12-26. They are in the code; change them deliberately. Rules for working with owned data are in [services/relay_core/CLAUDE.md](../services/relay_core/CLAUDE.md) ("Ownership" and "Versioned database files").

| Topic                        | Choice                                                                                                                                                                                                              | Reason                                                                                                                                                                                      |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The owner type               | `OwnerId`, a `NewType` over `str`, in `relay_core/owner_id.py`. It is not `UserId`: a user becomes an owner in one function, `owner_id_of_user()`                                                                   | mypy refuses a user id taken from a request where an owner is expected. The conversion is one place to look at, and it is where an account layer would go                                  |
| The owned store              | One class per owned table, bound to a connection and an owner: `OwnedNotifiers`, `OwnedDeliveries`. "Tenancy design" calls it `OwnedStore`                                                                          | The SQL stays one module per table. One class for every owned table would grow with each feature                                                                                           |
| Jobs over every owner's rows | `deliveries/all_owners.py`: the due retries and the pruning. The console db has no such module yet                                                                                                                  | Nothing needs every owner's notifiers: the retry worker looks a notifier up for the owner of the row, and startup loads the admin's. The module comes with the first job that needs it     |
| Notifiers table              | `owner_id TEXT NOT NULL` and an index on `(owner_id, created_at)`. The primary key is still the notifier id                                                                                                         | Ids are random and unique in the deployment, so a row is found by id and owner together                                                                                                    |
| Delivery rows                | Key `(owner_id, relay_id, delivery_id, notifier_id)`. The `relay` column is renamed `relay_id`                                                                                                                      | As designed. A relay that re-sends a delivery now looks only at its own rows                                                                                                               |
| An owner on a notifier       | `BaseNotifier.owner_id`: the owner of the stored record, `None` for one built from env                                                                                                                              | `notify()` gets a list of notifier objects, not records, and must be able to compare                                                                                                       |
| What `notify()` does         | A notifier of another owner in the list: `NotifierOwnerMismatchError` before anything is sent, to anyone. The fills stay unmarked                                                                                   | It can only come from a bug. Skipping that notifier and sending to the rest would hide it; the poller's outage alert reports a dispatch that keeps failing                                 |
| The owner of an env relay    | `main` passes the admin to `registry.load_relays(env_relays_owner_id)`. The registry refuses an owner with the flag off and no owner with it on                                                                     | Explicit, and one of two silent failures is ruled out: relays that run on env notifiers while the console edits the store                                                                  |
| Live reload                  | `apply_notifiers(relays, owner_id=…, records=…)` rebuilds that owner's relays only. The lock that serialises changes is still one for the whole console                                                             | Another user's lists are not even rebuilt. A lock per owner is in the review's list, for when there are several users                                                                      |
| New file names               | `console.sqlite` and `deliveries.sqlite`. The files without a version, `console.db` and `deliveries.db`, are looked for next to them                                                                                | No number in the name: later schema versions are in `PRAGMA user_version`, not in the name                                                                                                 |
| A path that names an old file | `CONSOLE_DB_PATH` or `DELIVERIES_DB_PATH` set to a file with tables and no version stops the start. The message says to set a new file name in the same directory and to name the old file `console.db` or `deliveries.db`, and to rename its `-wal` file with it if there is one | The old file is never changed in place                                                                                                                                                     |
| Schema version               | 1 for both files. Any other version is refused, a newer one included. No step from one version to the next exists yet                                                                                               | There is only one version. The first schema change adds the step, in `open_versioned_db`                                                                                                   |
| How the copy is published    | Into a working copy next to the new name, upgraded in one transaction, then linked under the new name, which fails if the name is taken. The directory is locked meanwhile                                          | The new file appears complete or not at all, and of two processes starting together one publishes and the other waits for it. A rename would overwrite                                     |
| Console db migration         | Two steps around the admin's creation: the copy sets the notifiers aside in a `legacy_notifiers` table, then `adopt_legacy_notifiers` gives them to the admin                                                       | The admin may not exist in the old file, and creating it needs the password from env. Each step is one transaction, and a later start finishes an interrupted one                          |
| Deliveries db migration      | One step, after the admin exists: the copy is published with every row already owned                                                                                                                                | Nothing has to wait                                                                                                                                                                        |
| What the copy leaves out     | Sessions keyed on a shared password, and any table the build does not know                                                                                                                                          | The first belong to no user. The second would stay in the file with nothing reading or pruning it                                                                                          |
| The old files                | Opened read-only, never changed, never deleted here. SQLite may create their empty `-wal` and `-shm` files next to them                                                                                             | They are the way back. The encryption pull request deletes them                                                                                                                            |
| Test delivery with no relay  | A user who runs no relay gets a test payload named after the first known broker, with the id env gives that broker (`ibkr`)                                                                                         | The payload needs both fields. It names no other user's data, but it is the id of the admin's relay: give it a neutral value when relays move to the database (phase 5)                     |
| Admin routes                 | None exist, so the test "a normal session gets `404` on every admin route" is not written                                                                                                                           | It comes with the first admin route, in the registration step                                                                                                                              |
| Two users in tests           | The second user is inserted straight into the users table by a test helper                                                                                                                                          | Nothing in the product creates a user but the admin yet                                                                                                                                    |

### Chosen during encryption

Agreed with the project owner point by point on 2026-12-26, reviewed by a security agent before the code was written. The design is under "Secrets at rest" in "Tenancy design". Rules for working with encrypted values are in [services/relay_core/CLAUDE.md](../services/relay_core/CLAUDE.md) ("Encryption"); the operator's side is in the README ("Encryption of stored secrets").

| Topic                            | Choice                                                                                                                                                                                                                                       | Reason                                                                                                                                                                                                                                                |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| How the key reaches the relay    | A file, `.secrets/encryption_key`, in a directory mounted read-only into the `relays` container only (`/run/relayport-secrets`, `ENCRYPTION_KEY_PATH`). Read once at startup. The CLI pushes it                                              | Env vars show up in `docker inspect`, and `.env` is loaded by `market_data` too. The directory is mounted, not the file: it may be empty, so the flag-off path needs no key                                                                           |
| One key per stack                | `.secrets/` (droplet), `.secrets.local/`, `.secrets.test/`. All gitignored; only the first is pushed. `make dev` and `make e2e-up` create theirs                                                                                             | A development machine never needs the key of the droplet to run the stack                                                                                                                                                                             |
| Before a push                    | The CLI compares the SHA-256 of the droplet's key with the local one and stops when they differ, or when the droplet cannot be asked. `make sync`, `make deploy` and `make resume` all do it, before anything is transferred                 | Replacing the key would leave the relay unable to read its store. A failed connection must not look like a droplet without a key                                                                                                                      |
| Checks on `make deploy`          | `_pre_sync_hook` now runs on `make deploy` too                                                                                                                                                                                               | It closes an open question: a first deploy with a missing password or key started a relay that exits                                                                                                                                                  |
| Keys derived from the file       | HKDF-SHA256 gives one key for the stored values, one for the dedup hashes and an id that names the key                                                                                                                                       | No two uses share a key, and the id reveals nothing about it                                                                                                                                                                                          |
| Format of a value                | `v1:<key id>:<base64 of nonce, ciphertext and tag>`, AES-256-GCM                                                                                                                                                                             | The key id tells a wrong key from a damaged value without trying to decrypt                                                                                                                                                                           |
| What a value is tied to          | Associated data: format version, key id, table, owner, row and field. For a payload the row is its whole key: relay, delivery and notifier                                                                                                   | A value copied to another row, field or owner does not decrypt                                                                                                                                                                                        |
| What is encrypted                | `settings` and `secrets` of a notifier as one value each, and the payload of a waiting retry. Names, scope, states, dates and short reasons stay readable                                                                                    | The URL and the header are in `settings`, and both can hold a token. The API still returns what it returned before                                                                                                                                    |
| Book-trade dedup keys            | An HMAC-SHA256 of the relay id and the key, with the console on. Stored rows are converted at startup. With the flag off the keys are the same as before                                                                                     | Turning the flag on or off, or changing the key, can produce one duplicate webhook for a book trade within the 18-hour window. Accepted: no trade is lost                                                                                             |
| Wrong key                        | Every key named by a stored value, and by a marker in the console db, must be loaded. Checked read-only, before anything is written                                                                                                          | The marker catches a wrong key when no notifier is stored                                                                                                                                                                                             |
| A value that cannot be read      | A damaged notifier stops the start. A damaged payload ends its retry as `failed`, with the usual alert                                                                                                                                       | A notifier that silently disappears would stop deliveries; one lost retry must not stop every relay                                                                                                                                                   |
| Schema version                   | 2 for both files. `open_versioned_db` takes the steps from earlier versions, and only the startup passes them                                                                                                                                | The first use of the version introduced by part 3                                                                                                                                                                                                     |
| Removing the readable data       | `secure_delete`, then `VACUUM`, then a checkpoint that truncates the write-ahead file. If the checkpoint cannot finish, the start stops and the next one does it again                                                                       | Tried on macOS and in the image: without them the old values stay in the file                                                                                                                                                                         |
| The files of the earlier version | Deleted once every value in the new files was read back, and only when this version made the copy. An old file next to a database that existed already is reported at each start, not deleted                                                | The relay cannot know that such a file was copied, so deleting it is the operator's decision                                                                                                                                                          |
| Changing the key                 | `make encryption-key CHANGE=1`, `make sync`, `make encryption-key FINISH=1`. The old key is supplied next to the new one as `encryption_key.previous`. The last command deletes it, after asking the relay (`relay_core.previous_key_check`) | The design said "for one start". A restart must not depend on the operator removing a file in time, so the relay accepts both until the change is finished                                                                                            |
| Logs and alert emails            | For a notifier of the console, a failure is logged and emailed as its short reason (an HTTP status or an error type), not as the exception text. `httpx` no longer logs request URLs with the console on                                     | Both contained the full webhook URL, which is now encrypted in the store. The cost: the receiver's reply is no longer in the logs. Each delivery line and alert names the notifier's id, which leads to it in the console (`/console/notifiers/<id>`) |

### Chosen for the Google Sheet notifier

Agreed with the project owner point by point on 2026-12-26, before any code was written. What the notifier does is under "Google Sheet notifier" above; this is how it is built. The pull requests are under "Phase 2", part 2. Google's rules were read in its documentation on 2026-12-26; the links are at the end of this section. Two agents then reviewed it the same day, one on Google's sign-in and APIs, one on security. Both said "ready with changes". The project owner agreed to their changes, and they are part of the text below. The rows marked "implementation" were not discussed one by one: they follow from the rest, and can change while building.

**Google sign-in**

| Topic | Choice | Reason |
| --- | --- | --- |
| Client | One "Web application" OAuth client per deployment, owned by the host. Two Google Cloud projects: one for development, one for production | Google asks for separate projects, and a production client may not list a localhost address |
| Client id and secret | `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` in `.env.relays`. Neither set: the Google Sheet type is not offered. Only one set: the relay does not start | `.env.relays` is loaded by the `relays` container only |
| Scope | `drive.file` and nothing else | It reaches only the files the user picks, and Google classes it as non-sensitive. The grant is write access to the whole file: Google has no scope for one tab |
| Flow | Server-side authorization code flow, in a popup, with Google's file picker inside the sign-in (`trigger_onepick=true`, `prompt=consent`, `access_type=offline`) | One trip signs in and picks the file. No Google script in the page, no token in the browser, no API key |
| Known risk of that picker | Google's overview assigns it to desktop and mobile apps, and no text says that a web client may or may not use it. The project owner tested it with a web client on 2026-12-26: the picker appeared and `picked_file_ids` came back. If Google stops supporting it, existing notifiers keep writing, and only choosing a file breaks | The fallback is Google's JavaScript picker, on a page of its own with its own Content-Security-Policy |
| `state` | Random, single use, valid for 10 minutes, tied to the session and the user that asked for it | Without it an attacker can attach their own Google account to someone else's notifier |
| PKCE | `S256`, with the verifier kept next to the `state` on the relay | Without it, someone who steals a code can post it with their own valid `state` and get a token for another person's files. Google's metadata lists it; its web server guide does not mention it. Confirmed with a real client on 2026-12-28: it works with the picker, and a wrong verifier is refused |
| Way back | Google returns to a static console page, `/console/google/return`. It removes the code from its address, then posts the code, the `state` and the file id to the API | The `SameSite=Strict` cookie is not sent on Google's redirect, but it is on a request made by our own page |
| What the relay checks | `state` against the session, then the granted scope, because a user can untick it. It then asks Google for the file with that user's token, shared drives included: it must be a spreadsheet, not in the bin, that the user can edit | The file id comes from the browser and is not trusted |
| Which account it is | Google's `permissionId`, from the Drive `about.get` call, never the email. "Reconnect" refuses another account than the one it repairs. Changing the file with another account creates or uses that account's connection | `login_hint` is only a hint. Storing another account's token in a connection would break every notifier that uses it |
| Sign-in cancelled, or no file picked | The form says so and stays as it was. It also offers to start again when no answer comes, because some Google errors never return to the console | |
| From the popup to the form | A `BroadcastChannel`, not `window.opener`. The message carries the id of this attempt, and never the code or the `state` | Google's pages may cut the link between a popup and the page that opened it. Every open form receives the message |
| Storage | A new owned table, `google_connections`: one row per user and Google account. The refresh token, the account's email and its Google id are encrypted. A keyed hash of the Google id, with a derived key of its own, is unique per owner. Access tokens are kept in memory only, by owner and connection | Notifiers point to a connection. An encrypted value differs each time, so only the hash can find the same account again |
| Pending `state` values (implementation) | In memory, a small number per user | A restart only means starting the sign-in again |
| Refresh | One at a time per connection, and storing a new token takes the same lock. `invalid_grant` marks the connection as ended only if the stored token is still the one that failed. A network error or a 5xx is temporary. `invalid_client` or `deleted_client` alerts the host and asks nothing of the user | A refresh that started before a reconnect must not end the new connection |
| Quiet connections | Each connection is refreshed about once a week | Google ends a refresh token that was not used for six months |
| Disconnect | Names the notifiers that will stop and deletes the row. The grant is revoked at Google only when no other connection of the deployment has the same Google account. A token replaced by a newer one is never revoked. Deleting a notifier does not disconnect. Deleting a user follows the same rule: it disconnects each of their accounts through the same function (`GoogleConnections.disconnect`) before the user's row goes | A revocation ends every token our project holds for that Google account, those of another console user included |
| When the grant ends | "Reconnect Google" on the notifier, and one email. Reconnecting asks Google for the files of all the notifiers of that connection (`file_ids`, `allow_multiple`), then checks each one and lists those that must be picked again | Google does not say whether the access to a file survives a revocation. In the test of 2026-12-28 it did, but one test is not a promise |
| Redirect address | Built from one setting for the console's public address (`CONSOLE_PUBLIC_URL`), followed by `/console/google/return`. To move the console to its own host name: register the new address next to the old one, switch, remove the old one. Google says a change takes 5 minutes to a few hours | A changed redirect address is not among Google's reasons for a token to stop working, so users should not have to reconnect |

**Choosing the file and the tab**

| Topic | Choice | Reason |
| --- | --- | --- |
| Content-Security-Policy | Unchanged | Nothing from Google runs in the console's page |
| Changing the file | Through the popup again, with the known account preselected (`login_hint`). Google shows its permission screen each time | People rarely change the file. The alternative that opens the picker directly needs a token in the browser and Google's script in the page |
| Tab | A dropdown filled by the relay, reloaded each time the form opens. Tabs that hold only a chart or a connected data source are left out. Hidden tabs, and tabs protected against this user, are marked | |
| What is stored | The connection, the file id and the **tab id**, with the file and tab names for display, in the notifier's encrypted settings | Google never changes a tab's id, so renaming a tab breaks nothing |
| Whose connection | The API refuses a connection of another user | |

**The JavaScript columns**

| Topic | Choice | Reason |
| --- | --- | --- |
| Engine | QuickJS compiled to WebAssembly (`quickjs-emscripten`, 0.32.0 when tried) in Node | Tried on 2026-12-26: the code sees no network, process, `require` or timer, and an endless loop, a runaway regular expression, endless recursion and excessive memory use are all stopped |
| Name of the container | `user_code_sandbox` | It says whose code runs there and why it is locked in |
| Where it runs | Its own container, built in this part, and the only place the code ever runs. The relay reaches it through a Unix socket on a shared volume | The socket lets the container have no network at all. A temporary version inside the relay would have been thrown away |
| The container | No network, read-only file system, `no-new-privileges`, no user's code as root or with a capability (the main process is root with three, see "Isolation"), no secrets, limits on memory, CPU and processes. The process that runs the code is the first one killed when memory runs out. The socket is on a small memory volume, mounted read-only in `relays` | See "Before registration opens" |
| When it is started | Only when Google is configured, behind a Compose profile of its own, as the `console` container has one | A deployment without Google Sheet must not spend memory on it |
| Isolation | One process per part of a payload, **with a system user of its own**, and a fresh engine per trade | One user's trades must never reach another user (project owner, 2026-12-27). With one system user for all runs, code that escaped both the engine and Node could have read other users' trades and written them into its author's sheet. Only root can start a process as another user, so the main process, which never runs users' code, is root in the container with three capabilities (`SETUID`, `SETGID`, `KILL`). What remains: a hole in the engine together with a second one, in Linux or in the main process |
| Limits | 300 ms per trade, 10 s per run, 16 MB of engine memory (a WebAssembly memory of fixed size: the engine's own limit does not cover the total), **one run at a time**, deliveries before previews. A process over its time is killed | The engine's own limits are not exact: a memory-heavy loop ran for 637 ms against a limit of 300 ms, and hostile code took one process to about 240 MB (both on macOS). Two of those do not fit a droplet of 512 MB. The container's memory limit is set from a test with hostile code; if it does not fit, the droplet needs 1 GB |
| What the code receives | Every field of the trade under its webhook name, **`raw` included**, plus `broker` and `relayId`. A user can reuse a field's name for their own variable. The example above says `ticker`; the field is `symbol` | The user decides what goes into their sheet, account numbers in `raw` included. Decided by the project owner against the first proposal, which left `raw` out |
| Result | A non-empty array of text, finite numbers, booleans or empty values: at most 50 cells, 1,000 characters per cell, 5,000 per row. Checked and turned into one text of limited length **inside the engine**, then checked again by the relay | Reading a hostile result from outside the engine hung for more than 15 s: the time limit does not cover it |
| What the relay accepts from the container | A reply of limited size, within one deadline that includes the wait for its turn. Error texts are cut and stripped of control characters | The relay does not trust the container. A limit on each read would let a slow reply go on without end |
| Text | Always written as text, never as a formula | A value from a broker must not run as a formula in the user's sheet |
| Time zones | The engine runs in UTC. Asking for a time zone fails with a clear message | QuickJS has no `Intl`: it ignored the time zone and returned a wrong time without an error |
| When the code fails | No row of that part is written, and it is tried again with the notifier's code of that moment. The user sees the error and its line in the console; it is stored encrypted. The logs only say that the user's code failed | A user who fixes the code while the trades are kept loses nothing. An error text can contain trade data |
| Preview | "Run" runs the unsaved code in the same container, on the latest trade of each source and on samples: a stock buy, a stock sell, an option, a crypto trade. Code that does not parse cannot be saved; a trade that fails is a warning | Someone who trades only options may write code that fails on a stock |
| Protecting the relay from previews | A second preview of the same user is refused at once, before it takes a thread. Previews and saves are limited from the pull request that adds them. Parsing the code and checking the file happen outside the lock that guards changes | The engines, the console and the session check share five threads |
| Latest trade | For each relay, the latest trade from each source, encrypted, of limited size, replaced by the next one. Only its owner sees it. Deleted with the relay or the user; for a relay defined in env, at the first start without it. Made-up fills are kept only for a relay loaded for fake fills, marked as made up and until the next start, so that the preview can be tried without a broker. If it cannot be stored, the trade is delivered all the same | `raw` differs per broker and per source, so the user must see real values to write code for them. This is an exception to "Trade content" under "Chosen during phase 2, part 1" |
| Turning off the latest trade | A setting of the relay, on by default, separate from how long a notifier keeps unsent trades. Turning it off deletes what is stored for that relay, and the preview then uses the samples only. Relays are still defined in env, so the choice is stored by owner and relay id, and the sheet form shows it next to the latest trade (implementation) | Decided by the project owner: what is stored of a user's trades is their choice |
| Shown with it | A warning when a trade has several fills: `raw` is that of the first fill, while the price, volume, cost and fee cover all of them. **Nothing marks a cell whose code read a missing `raw` value** (project owner, 2026-12-28): the user sees the empty cell, and writes code that looks at the source first. A later notifications section of the console could report it: see phase 4 | Otherwise a quantity taken from `raw` is wrong and nobody notices |

**The queue of trades to write**

Added after the reviews. In the first version, `notify()` ran the user's code and called Google itself. That could lose trades: with the sheet as the only notifier, the listener gives up after three retries, about 21 minutes, and a write over the limit had nowhere to wait.

| Topic | Choice | Reason |
| --- | --- | --- |
| What `notify()` does for this notifier | It commits the payload, encrypted, to the deliveries db in a new state, `waiting`. That counts as handled, **also when it is the only notifier**, and the fills are then marked | The thread that polls or listens does not run a user's code or wait for Google. The one exception is a notifier that keeps trades for 0 days |
| The rule it changes | "Never queue a retry when every notifier failed" gets an exception for this queue, in both `CLAUDE.md` files and their mirrors, in the pull request that builds it. Webhooks keep the rule. Mark-after-notify still holds: nothing is marked before the row is committed | |
| Who writes | A worker of its own, woken when a trade is queued. Users take turns | One user's backlog must not hold up the others |
| Large payloads | Written in parts of 25 trades. The number of trades written is committed after each part | 25 trades at 300 ms fit in one run. A first poll can bring hundreds of trades |
| **How long an unsent trade is kept** | **Set by the user for each notifier: 0 to 30 days, 7 by default.** The trade is tried again until then, and deleted as soon as it is written. When the time is up it is deleted and recorded as not delivered, with an email. A shorter time applies to the trades already waiting too | Decided by the project owner: how long their trades are stored is the user's choice |
| 0 days | The queue is not used and nothing is written to disk for it. The trade is sent once, directly, with a total limit of 15 s. If that fails and another notifier received it, the sheet never gets it. If the sheet is the only notifier, the engines send it again as they do today. The form says this | The cost of not storing: an outage of a few minutes can lose rows |
| Schedule (implementation) | After 1, 5 and 15 minutes, 1 hour, then every 6 hours. Saving the notifier or reconnecting the account tries at once | A user who has just fixed it should not wait 6 hours |
| Full queue | A limit per user, with an email before it is reached. Over it, a trade is handled as with 0 days | A broken sheet must not fill the disk for everyone |
| While the notifier is paused | New trades are skipped, as for any notifier. Trades already waiting stay until their time is up, and are written if it is turned on again. Deleting the notifier deletes them | The user chose how long they are kept |
| Numbers per run | The relay records, for each run of a user's code: the number of trades, the size in bytes, the time spent waiting and running, and the outcome (done, failed, timed out, refused because the queue was full), with the owner and the notifier. Kept for 30 days. The sandbox returns the waiting time with its reply, because the relay only sees the total | The relay knows whose trades they are; the sandbox must not. They show whether the limits fit real use: 25 trades per run, 8 waiting deliveries, one run at a time |
| Numbers of the whole queue | How many trades wait, and how long the oldest one that is due has waited. The host gets an alert when that is too long; from when is chosen in pull request 5. Trades that wait for their next try after a failure are left out | It says directly how late the rows are. A user's broken sheet is not a slow queue |
| What these numbers never hold | The code, the cells, the error texts or anything of a trade | The same rule as for the logs |

**How the queue is built**

Chosen on 2026-12-28 with the project owner, when pull request 5 was planned. A second reviewer then read the design against the code for lost trades, trades written twice, deadlocks and one user holding up the others; the rows marked "review" come from that.

| Topic | Choice | Reason |
| --- | --- | --- |
| What a notifier says about itself | It is a `QueuedNotifier`, a class of the core: it prepares a part without any outside effect, writes it in one step, can send directly, and says how many days it keeps trades. `notify()` tests for the class and names no service | The core knows no external service |
| What a send is | `notify()` is told: regular, replay or preliminary | A replay adds its rows again, a preliminary send is not written, and today `notify()` cannot tell them apart |
| Order in `notify()` | Webhooks first, the commit to the queue last, then the engine marks the fills | The commit is the step that must be closest to the mark |
| A trade already queued (review) | The queue remembers each trade of a notifier by a hash of its broker, order id and execution ids, for as long as delivery rows are kept. A trade it has seen is not queued again. The check and the commit are one transaction, and a check that cannot be read stops the queueing. **The hash is not keyed**, unlike what was first agreed: a keyed one would forget every trade at a change of the encryption key, and open a window for a duplicate row exactly then. It says no more than the `deliveryId` stored next to it, which is the same kind of hash | The `deliveryId` covers a whole payload: the listener sends one order, the poller every new trade, so a re-send after a crash or a failed mark almost never has the same id |
| What remains written twice | An order that gained a fill between the commit and a crash: its trade has other execution ids, so it is a row for the first fills and a row for all of them | Closing it means changing a row in the sheet |
| The mark (review) | Both engines try the mark again a few times before they give up | A dedup db that is busy for a moment must not cause a re-send |
| Parts | One stored row per part, with its trades encrypted. A written part is deleted in the transaction that counts its trades | A trade is deleted as soon as it is written, and progress cannot be half recorded |
| Before each write | The worker commits that it is about to send: the count of sends without an answer goes up by one, only if the delivery still waits, its time is not up and the count is the one it read. Any answer sets it back to zero. A connection that could not be opened takes the one back | After a crash nobody knows whether the write arrived. Three in a row end the part, as decided |
| Expiry against a write in progress (review) | Expiry leaves alone a part that committed "about to send" in the last two minutes | The thread that expires cannot see the worker's memory. Otherwise a trade can be in the sheet and recorded as lost |
| A part that is given up | The other parts of the delivery go on. The delivery ends as not delivered, with how many of its trades were lost | One part without an answer must not cost 275 other trades |
| The worker | Four threads of its own, at most one part per user at a time, the user served longest ago first. Woken by a commit, and it looks every 30 s | With one part at a time, each slow user delays all the others by up to 90 s |
| Runs of the user's code (review) | Every run for a delivery, from the queue or a direct send, takes a turn held in the relay, one user after the other. One direct send per user at a time | A user with 0 days and endless code would otherwise fill the threads that polls and logins use |
| Time limit of a run for a delivery | 30 s, from 25 | A preview can start between two runs of the queue, and 12 s of preview plus 12 s of run left one second |
| Code that fails as a whole (review) | A run that times out, crashes or does not parse holds back every trade of that notifier until its next try. A save tries at once | 200 parts would otherwise use 200 runs at each step of the schedule |
| State of a notifier (review) | One row per notifier: held back until when, first and last failure, last success | The hard stop of pull request 8 needs it, and 5,000 delivery rows should not carry it |
| "Not now" (review) | A notifier can answer that a part must wait until a time, before "about to send". It is not a failure | The write limits of pull request 8 |
| A relay removed from the notifier, while its trades wait | They stay until their time is up, as when it is paused | |
| `DEBUG_WEBHOOK_PATH` turned on while real trades wait | They wait. A trade queued for the debug inbox is ended when the variable is removed, and never reaches a real sheet | |
| More days | Apply to the trades already waiting, as fewer days do | |
| The limit per user | 5,000 trades and 64 MB. A payload is taken whole while the user is below the limit | A first poll of more than 5,000 trades could otherwise never be queued |
| Emails | To the owner: the first failure of a notifier, trades not delivered (one summary per notifier at most every 24 hours, with a mark on each delivery it reported), 4,000 trades waiting. To the host: the queue cannot be written, the sandbox is unavailable, the queue is late. Until registration the only owner is the admin, who gets them at the host's address; for another owner they are only logged | `send_alert()` knows one address |
| From when the queue is late | 15 minutes, counted from when the trade was due or from its owner's last turn that got an answer, whichever is later | Even 28 slow users cause about 14 minutes, so more means a stuck worker or an overloaded host |
| A stop of the relay | The relay handles the stop signal: the queue starts no new write and those in progress get the time Docker allows. A kill is still handled as a crash | Each deploy otherwise cuts up to four writes, and each is a possible duplicate row |
| A direct send without an answer | The delivery row counts them. Pull request 6 stops at three | A write that Google applies after the 15 s limit would be sent again without end |
| What stays on disk after a delete | SQLite's write-ahead file is truncated every minute | A deleted trade otherwise stays in it, encrypted, until SQLite reuses the space |
| SQLite's "WAL-reset" bug | No lock in this pull request. **SQLite is updated in a pull request of its own after this one.** | The image has 3.46.1 and Debian's package does not carry the fix (3.51.3, 3.50.7, 3.44.6). A lock around the queue alone leaves the webhook code that writes to the same file outside it |

**Writing to the sheet**

| Topic | Choice | Reason |
| --- | --- | --- |
| Request | One `spreadsheets.batchUpdate` with `appendCells`, by tab id, holding one row per trade, at most 25. One request at a time per file | Google applies it completely or not at all, so a retry after an error cannot repeat half of it. Google advises about one request a second per spreadsheet |
| Preliminary fills | Not written. With `IBKR_LISTENER_EXEC_EVENTS_ENABLED` the listener sends a trade first without its commission and again when it is final; only the final one becomes a row. `notify()` is told that a send is preliminary | Two rows for one trade otherwise. Today `notify()` cannot tell a preliminary send from a replay |
| Errors without trades | Nothing is written, and it gets no delivery row. If no notifier of the relay can carry errors, the user gets an email, rate limited. The same for a payload with trades and errors. **The engines send that email, not `notify()`** | A trade that was skipped must not go unnoticed. The poller and the listener drop most of these errors before `notify()` |
| What is retried | Every failure, while the trade is kept. Google's reason decides, not only the HTTP status: a quota error is temporary even when it is a 403; an API that is not enabled or a deleted client alerts the host; the rest (no access, file or tab gone) is shown to the user, who fixes it. A 401 refreshes the token once and tries again at once | Every failure is either temporary or something the user or the host can fix, and a retry uses the current settings |
| No answer from Google | A limit of 60 s. After three requests in a row that were sent and got no answer, that part is no longer tried, is recorded as not delivered, and the user gets an email. A connection that could not be opened does not count | Google may have written the rows. Trying for days could add the same rows each time |
| Google not configured, or a connection that is missing | The sends fail and the notifier shows why. The relay starts | One notifier must not stop every relay |
| Order | Rows are added at the bottom, in the order they arrive. A retried row can be below newer ones | Inserting by time means reading the sheet and guessing the time column; waiting would let one row hold back all the others |
| Test delivery | One real row with text in its first cell only, saying it is a test. The button says that it adds a row | It proves that writing works, books no trade and changes no total |
| `DEBUG_WEBHOOK_PATH` | While it is set, the notifier runs the code and sends the rows to the debug inbox. Nothing is written to Google, not even a test row. `make fake-fill` works only in that mode, as today | A made-up trade must never reach a real sheet |
| `poll --replay` | Adds its rows again | Sending again is what it is for |
| Hard stop | A Google Sheet notifier that has failed without one success for 7 days, or for as long as it keeps trades if that is longer, is paused. A recent failed attempt is needed, not only the elapsed time, and turning it on again starts the count again. Emails at the first failure, a day before the pause, and when it is paused. The form says why it is paused | It ends the work and the emails for a sheet that nobody repairs. Trades that arrive while it is paused do not reach the sheet |

**Store, API and UI**

| Topic | Choice | Reason |
| --- | --- | --- |
| Type names | `webhook` and `google_sheet`. The type of a notifier cannot change | |
| Models | Create, patch and view become unions told apart by `type`. **A patch must name the type**, and it must be the stored one | Without it the server cannot tell which fields to check. Only the console uses this API |
| Env | A Google Sheet notifier exists only in the console, never from env | It needs a user who signs in |
| Available types | The notifier list says which types can be added | Google Sheet is hidden when the host has not configured Google |
| Routes | Connections, files and tabs have their own package, separate from the notifiers and outside the core: `services/integrations/google/console/` | The core knows no external service. Decided with the project owner on 2026-12-28 |
| Type picker | "Add notifier" shows two cards, each with its own address. With only webhooks available it opens the webhook form directly | |
| Form | The shared parts (name, on or off, relays, test, save, delete) in one component; each type has its own fields. The sheet form is wider: code next to the trade's fields, and the resulting rows as a table | |
| Before connecting | Next to "Choose a Google Sheet": the relay gets write access to the whole file, and what it uses it for | Google requires this inside the product, just before its own screen |
| Code box | A plain monospace text box | A code editor is a large dependency and can replace it later without another change |
| Google accounts | A dashboard section with each account, the notifiers that use it, "Reconnect" and "Disconnect". Shown once an account is connected | Disconnecting can stop several notifiers, so it does not belong in the form of one |

**Limits**

Google allows 300 write requests a minute for the project and 60 per user, which seems to mean per Google account, and the same number of reads. A part of up to 25 trades is one write.

| Topic | Starting limit |
| --- | --- |
| Writes | 5 a minute guaranteed to each user, plus 40 a minute shared by all. With 50 users that is at most 290. **Raising the cap of 50 users means asking Google for more quota first**, or lowering the guarantee |
| Write over the limit | It stays in the queue and is written later. It is not a failure: no email, not counted towards the hard stop. With 0 days there is no queue, so it fails |
| Trades waiting (implementation) | 5,000 per user, with an email at 4,000 |
| Code | 10 KB |
| Rows | 1,000 per user and hour, checked before each part |
| Previews | 20 per user and minute, one at a time |
| Saves of a sheet notifier (implementation) | 20 per user and minute |
| Tab lists and file checks | 5 per user and minute |
| Google sign-ins, changing the file included | 10 per user and hour. Google also limits how fast an app gains users, without publishing the number |
| Google accounts | 3 per user |

These are guesses, like the other starting limits. They are constants in the code until the admin can change limits in the console.

**What Google requires before strangers can use it**

- The production project is "External" and "In production". In "Testing" only 100 listed users can sign in and their access ends after 7 days, so the admin needs this too.
- `drive.file` needs no app verification: no warning screen and no cap of 100 users.
- **Brand verification is a condition for opening registration.** It puts the product's name on Google's screen. It needs a public home page that is more than a login, a privacy policy on the same domain, and proof that the host owns the domain. Do it after the console has its own host name: a verified app that adds a redirect address must be verified again.
- **Also before registration**, from Google's user data policy: the text next to "Choose a Google Sheet", help on managing and deleting the data, and a public statement that Google's Limited Use rules are followed. Whether the last one is required for `drive.file` is unclear; it is published anyway.
- The Picker, Drive and Sheets APIs are enabled in the project.
- The client secret is shown once, when the client is created. Google deletes a client that nobody used for six months.

Sources: [web server sign-in](https://developers.google.com/identity/protocols/oauth2/web-server), [when a refresh token stops working](https://developers.google.com/identity/protocols/oauth2), [picker by redirect](https://developers.google.com/workspace/drive/picker/guides/desktop-mobile-picker), [the two pickers compared](https://developers.google.com/workspace/drive/picker/guides/overview), [scopes](https://developers.google.com/workspace/sheets/api/scopes), [append by tab id](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/request), [quotas](https://developers.google.com/workspace/sheets/api/limits), [account id](https://developers.google.com/workspace/drive/api/reference/rest/v3/about/get), [PKCE for clients with a secret (RFC 9700)](https://www.rfc-editor.org/rfc/rfc9700.txt), [user data policy](https://developers.google.com/workspace/workspace-api-user-data-developer-policy), [clients](https://support.google.com/cloud/answer/15549257), [audience](https://support.google.com/cloud/answer/15549945), [unverified apps](https://support.google.com/cloud/answer/7454865), [brand verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/brand-verification).

### Database: SQLite, its limits, and a move to Postgres

Discussed with the project owner on 2026-12-26, after part 3 of the tenancy foundation. The question was whether to build a database abstraction layer now, so that SQLite could later be swapped for a managed Postgres without touching the logic, and at how many users SQLite would start to suffer.

**Decided:** no abstraction layer now, and capacity is not something to work on while there are no users. The limits below are far beyond the 50 users the plan caps sign-ups at. What matters before the first users is under "Before registration opens", and none of it is about load.

**Where the SQL is today** (counted on 2026-12-26, about 75 statements):

| Area                                  | Statements | State of the boundary                                           |
| ------------------------------------- | ---------- | --------------------------------------------------------------- |
| Console db (`console_db/`)            | 33         | One module per table, owner-bound store classes                 |
| Deliveries db (`deliveries/`)         | 17         | The same pattern                                                |
| Dedup (`dedup/`)                      | 13         | A library of functions; the engines open the connections        |
| Watermarks and the bridge cursor      | 8          | Inline in `poller_engine.py`, no boundary                       |
| Exchange-rate cache (`fx/store.py`)   | 4          | Its own small module                                            |

Eight files outside the three database packages (`console_db/`, the deliveries store modules, `dedup/`) name `sqlite3`, to hold a connection or to catch its errors: `main.py`, the notifier routes, the admin sync, the recorder, the retry worker, `poller_engine.py`, `fx/store.py` and the IBKR adapter.

**Why no abstraction layer now.**

- The easy part is small and can be done at any time: closing those leaks (callers get a store, not a connection, and catch a store error), and the SQL dialect. The SQLite-only constructs are few: `INSERT OR IGNORE` and `INSERT OR REPLACE` (14 uses), `BEGIN IMMEDIATE` (6), ordering by `rowid`, a prefix `LIKE` in dedup, and two aggregate shortcuts in the delivery summary.
- The hard part is not SQL, and no layer written today would hide it:
  - **Connections.** Every operation opens its own connection inside a worker thread, which costs nothing with a local file. Postgres needs a pool.
  - **Failure in the delivery path.** Mark-after-notify assumes the mark almost never fails. With a database over the network, a timeout between the send and the mark is a normal event, and each one is a duplicate webhook. That changes engine logic, not only the store.
  - **Locking.** `BEGIN IMMEDIATE` takes one writer lock for the whole file. The admin's creation, the env import and a key change rely on it.
  - **Schema versions.** `versioned_db.py` is built on a SQLite feature, `PRAGMA user_version`.
  - **Tests and local runs.** The Python tests use throwaway SQLite files and run in about 13 seconds. Postgres needs a database in CI, in the E2E stack and in `make dev`.
  - **The flag-off path.** A relay with no console must still run with no database server, so SQLite stays and there would be two backends to maintain, not one replaced.
- A layer designed against one backend encodes that backend's assumptions. Which ones only shows when the second backend is written.

**What to do instead.**

- Close the leaks as each area is touched. Phase 5 reworks relays and watermarks, so most of it belongs there.
- Write new SQL in a portable form where one exists.
- Build the trades history (phase 3) behind the same store pattern: it is the table most likely to outgrow SQLite.
- When the move happens, use SQLAlchemy Core with Alembic instead of a second set of hand-written statements. It brings the dialect, the pool and the migrations together.

**How far SQLite goes.** Scenario given by the project owner: an average user has 5 trades a day and one relay polling at the default interval (10 minutes). That is 144 polls a day, each with two or three indexed reads, and about 25 small write transactions a day (per trade: the dedup mark, the watermark, one delivery row per notifier).

| Users   | Write transactions a day | Average per second |
| ------- | ------------------------ | ------------------ |
| 1,000   | 25,000                   | 0.3                |
| 10,000  | 250,000                  | 3                  |
| 100,000 | 2,500,000                | 29                 |

SQLite commits one writer at a time per file, and each commit waits for the disk: a few hundred commits a second per file on an SSD (an estimate, not measured on the droplet). Dedup, metadata and deliveries are separate files and do not queue behind each other. Trades cluster around market open, so peaks are well above the average.

What gives way first, in order:

1. **Around 150 to 300 relays: the worker threads, not the database.** Polls, sends, retries and console requests share Python's default pool, 5 threads on one CPU, and a poll holds a thread for the whole broker fetch. The range assumes 10 to 20 seconds per fetch, which was not measured. This is the fair queue under "Many users in one process".
2. **Around 5,000 to 10,000 users: one dedup query.** `get_recently_processed_order_ids` reads a relay's rows with a prefix `LIKE`, which SQLite cannot serve from the index. Measured on 1.8 million rows in memory (2,000 users with 90 days of fills): a full table scan, 49 ms; the same rows read as a range on the key use the index and take 0.1 ms. At about 10,000 users the file is about 1 GB (estimated at 100 KB per user), no longer fits in a small droplet's memory, and each scan reads from disk. The fix is one line.
3. **The metadata file under bursts.** It is not in write-ahead mode, so a writer blocks readers. Every poll reads its watermark there and a listener writes its cursor on every message. Contention shows as "database is locked", and a failed mark after a send is a duplicate webhook. No user count can be put on it; at 5 trades a day it is far off.
4. **Around 50,000 to 100,000 users: the write ceiling at peaks.** By then one process on one droplet has run out of memory and CPU anyway.

**What a larger droplet changes** (4 vCPUs and 8 GB, in place of 1 vCPU):

| Limit                                    | Small droplet                   | 4 vCPUs, 8 GB                   | Why                                                           |
| ---------------------------------------- | ------------------------------- | ------------------------------- | ------------------------------------------------------------- |
| Worker threads                           | 5                               | 8                               | Python sizes the default pool as cores + 4                    |
| Relays the pool can poll                 | 150 to 300                      | 240 to 480                      | Polls wait on the broker: this is a setting, not hardware     |
| Dedup file that stays in memory          | About 1 GB, near 10,000 users   | About 6 GB, near 60,000 users   | More page cache                                               |
| Commits per second per file              | A few hundred                   | The same                        | A commit waits for the disk, not the CPU                      |
| Metadata file blocking readers           | Present                         | The same                        | It is a locking mode, not a resource                          |
| Python work in the relay process         | One core                        | One core                        | The interpreter runs one thread of Python at a time           |
| A second machine, backups                | Missing                         | Missing                         | Not a capacity question                                       |

- The extra memory postpones the dedup scan's cliff but does not remove it: the cost of one scan grows with the table and the number of scans with the users, so the total grows with the square. From the 49 ms measured: about 3.5 thread-hours a day at 10,000 users, 30 at 30,000 and 85 at 50,000, out of the 192 that 8 threads give for everything.
- Three of the four cores stay mostly idle. Only work that releases the interpreter lock runs in parallel (SQLite queries, Argon2, TLS). If a poll costs about 20 ms of CPU (not measured), one core is full near 30,000 to 50,000 users.
- So a larger droplet is a reasonable first move and cheaper than any rewrite, but it does not help where trouble comes first. In order of value: a larger pool of their own for the engines (thousands of relays on either droplet), the three small fixes below, then the larger droplet once memory is what is short, which will most likely be listener connections and the trades history.

**The three small fixes**, already in "Review of the tenancy design" under "SQLite under load": a range instead of the prefix `LIKE`, write-ahead mode and a busy timeout on the metadata file, and pruning dedup rows daily instead of only at startup. To be done when phase 5 reworks that code; nothing needs them sooner.

**What will force a move to Postgres.** None of it is load:

- **A second machine.** SQLite files on a local disk cannot be shared by relay processes on two hosts. This comes with the need for redundancy.
- **Backups.** Not designed (see "Open questions"). A managed database provides them.
- **The trades history (phase 3).** The only table that grows without bound: about 1,800 rows per user and year. With raw payloads kept, an estimated 20 to 40 GB a year at 10,000 users: a disk and backup problem before a speed problem.

**Not verified:** every figure above except the two query timings is an estimate. Not measured: commits per second on the droplet, the duration and CPU cost of a poll, the size of a dedup row on disk, the memory of a listener connection.

## Architecture

```
Browser
   │  https://trade.example.com/console/...
   ▼
Caddy ──── /console/api/* ───▶ relays:8000          (aiohttp, existing process)
   │                           ├─ session auth
   │                           ├─ notifier CRUD + test-send
   │                           └─ console db (SQLite, named volume)
   └────── /console/*     ───▶ console:80     (static bundle, SPA fallback)
```

### Where the code goes

Decided with the project owner on 2026-12-25, after part 1 of the tenancy foundation was written in a flat `console/` package. Rules for working on it are in [services/relay_core/CLAUDE.md](../services/relay_core/CLAUDE.md) ("Where console code goes").

| Package                            | Holds                                                                                                             | Today                                                                                 |
| ---------------------------------- | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `services/console_ui/`             | The UI (React). Renamed from `services/console` so that the name says which side it is                            | Sign-in page, notifiers                                                               |
| `services/relay_core/console/`     | The HTTP side only, the backend of the UI. One package per feature, plus the shared handler tools and the API contract | `auth/` (sign-in, passwords, sessions), `notifiers/` (routes, API conversion with one module per type, test delivery) |
| `services/relay_core/console_db/`  | Every SQL statement on the console db, one module per table, and the `UserId` type                                | `users`, `sessions`, `notifiers` (`OwnedNotifiers`), `connection`, `all_owners`        |
| With the engines                   | What the registry, the engines or a worker need with no request involved                                          | `notifier/`: stored records, relay scope and live reload, env import, and one package per type (`webhook/`) |

- **The test for new code:** does an engine, the registry or a worker need it with no request involved? Then it is not console code. Is it SQL on the console db? Then it goes in `console_db/`. Only what serves a request goes in `console/`.
- **Dependencies point one way:** `console` → `notifier` → `console_db`. Nothing in `console_db/` or `notifier/` imports `console`; `main.py`, `registry.py` and the app factory do, to switch it on, and the CLI reads its env getters.
- **"Console db" is the name of the database.** It was called the "config store" until 2026-12-25. The name was dropped because the file holds users and sessions too, and "config" already means an in-memory settings object in this codebase (`PollerConfig`, `WebhookConfig`).
- **Part 3 of the tenancy foundation built on this.** The owner-bound stores are with their tables (`console_db/notifiers.py`, `deliveries/store.py`), and the jobs over every owner's rows in `deliveries/all_owners.py`. Two modules sit at the root of `relay_core/`, next to `relay_id.py`, because the engines, both databases and the console all use them: `owner_id.py` and `versioned_db.py`.
- **Phase 5 follows the same split:** a `relays` table module in `console_db/`, the relay routes in `console/relays/`, and what starts and stops a relay with the engines.

### Notifier refactor

- Each notifier type gets a Pydantic config model with `ConfigDict(extra="forbid")`, joined into a discriminated union on `type`.
- **What only one type has is in its own package** (`notifier/webhook/`), and what every type shares is at the root of `notifier/`. Added by pull request 1 of the Google Sheet notifier, together with the unions of the API models.
- **A failed send says itself what to do next**: `NotifierSendError` answers two questions, whether to try again within the same dispatch and whether to try again later. `notify()`, the listener and the retry worker read the answers and know nothing of `httpx`.
- Notifier constructors take a typed config. A separate builder creates that config from env, so the flag-off path behaves exactly as today.
- The alert formatter stops reading private attributes (`getattr(notifier, "_url")`) and calls an explicit description method instead.
- `DEBUG_WEBHOOK_PATH` keeps overriding every webhook URL. The console must show that the override is active, or the displayed destination is misleading.

### Console db

- `services/relay_core/console_db/` holds the SQL: `connection.py` opens the SQLite file at `/data/config/console.sqlite` on the `relay-config` named volume, and each table has its own module (`users.py`, `sessions.py`, `notifiers.py`). The file carries a schema version and is refused when it has another one.
- It follows the existing SQLite rules: connections created inside the worker thread, explicit `commit()` after every write.
- Notifier row: `id`, `owner_id`, `type`, `name`, `enabled`, `relays` (null means all relays of its owner), `settings` (non-secret fields), `secrets`, `created_at`, `updated_at`.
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

- `latest_trades.py`, `latest_trade_recorder.py` — the latest trade of each relay and source, and the thread that writes them (phase 2, part 2, pull request 4).
- `store.py` — SQLite, one row per `(owner_id, relay_id, delivery_id, notifier_id)`, read and written through `OwnedDeliveries`. `all_owners.py` — the worker's jobs over every owner's rows. `recorder.py` — what `notify()` writes while it dispatches. `retries.py` — the worker. `settings.py` — env getters.
- `notify()` takes `record_deliveries` and `paused_notifiers`. Only the two call sites that mark fills afterwards pass them (`poll_once`'s main send and the listener's `_send_and_mark`), from `BrokerRelay.records_deliveries` and `BrokerRelay.paused_notifiers`, which the registry and `apply_notifiers()` set.
- A `delivered` row is committed right after each send; a `retrying` row (with the payload) is committed before `notify()` returns, which is before the fills are marked.
- The worker is one task started by `main.py`. Each cycle runs in one worker thread with its own connections, so two attempts at the same row never overlap. Its updates only touch rows still in `retrying`.
- `GET /notifiers` adds `deliverySummaries`: per notifier, the last state and time, the number of deliveries waiting for a retry, and the number the relay gave up on in the last 24 hours.

### Auth

As built in phase 0 and changed by the tenancy foundation, part 1.

- A user signs in with a sign-in name and a password. The password is checked against the Argon2id hash in the `users` table (`console/auth/passwords.py`).
- The admin is the only user. At each start, `console/auth/users.py` creates it or updates it from `CONSOLE_USER` and `CONSOLE_PASSWORD`, each read by a single getter that fails fast on a bad value. A changed password ends the admin's sessions.
- Sessions are server-side rows with a random token, stored hashed, with an expiry and the id of their user. The middleware puts the session, with that id, on the request.
- Cookie: `HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/console`.
- Login attempts are rate limited per client, and at most 2 passwords are checked at a time.
- `CONSOLE_USER` and `CONSOLE_PASSWORD` are conditional, so they cannot go into `required_env`. `_pre_sync_hook` validates them when the flag is on.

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
| `PATCH /notifiers/{id}`     | Update; the stored `type` is required, an omitted secret is kept, a null clears it       |
| `DELETE /notifiers/{id}`    | Delete a notifier                                                                        |
| `POST /notifiers/test`      | Send a test with unsaved values                                                          |
| `POST /notifiers/{id}/test` | Send a test with the saved values; an optional body is a patch applied for the test only |
| `GET /relays`               | Relay names, for the scope selector                                                      |
| `PATCH /relays/{id}`        | Keep the relay's latest trades or not (phase 2, part 2)                                  |
| `GET /sandbox-code/preview-trades` | What a preview runs on (phase 2, part 2)                                          |
| `POST /sandbox-code/preview` | Run unsaved code (phase 2, part 2)                                                      |

Request and response models are registered in `SCHEMA_MODELS` so `make types` exports them to `types/typescript/`, which the UI imports directly.

### Frontend

Implemented in phase 1, in `services/console_ui/`. Rules for working on it are in [services/console_ui/CLAUDE.md](../services/console_ui/CLAUDE.md).

- Vite, React, TypeScript strict, Mantine, TanStack Query for server state, React Router for the drawer routes, Vitest and Testing Library for tests.
- API types come from the generated `ConsoleApi` namespace through a `tsconfig` path (`@relayport/types`). They are type-only imports, so nothing from `types/` is bundled.
- Local development: `make dev` runs the local stack with the console turned on by `.env.local`, the only env file that stack reads (so its console never imports the droplet's notifiers), restarts the backend when its source changes, and runs the Vite dev server with hot reload. `make console-dev` runs the Vite dev server alone, proxying `/console/api` to a backend (`API=`, default the local `relays` container).
- Tests run the whole app against an in-memory fake of the console API (`src/test/fakeApi.ts`) that enforces the rules the UI depends on: session, CSRF header, write-only secrets, patch semantics.

## Build and deploy

Implemented in phase 1. The droplet never runs Node.

1. `make sync LOCAL_FILES=1` and `make deploy` keep their guards (on `main`, clean tree) and their checks. `make typecheck`, `make lint` and `make test` now include the UI's.
2. As the last check, the CLI runs `npm ci` and `npm run build` in `services/console_ui/`, producing a gitignored `dist/`. It stops with a clear message if `npm` is missing or a step fails. Nothing has been transferred or provisioned at that point.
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
3. **Turn the console on.** In shared mode, first make sure the host project's Caddy imports `console.caddy`; without it `/console/` is not routed. Set `WEB_CONSOLE_ENABLED=true` and `CONSOLE_PASSWORD` in `.env`, then run `make sync` (it validates the password). The console also needs an encryption key: run `make encryption-key ENV=prod` first and keep a copy of the file elsewhere. On that boot the relay imports the env notifiers into the store, and the store wins from then on. Open `https://trade.example.com/console/`, sign in, confirm the imported notifiers are listed, and send a test delivery. Check the layout on a phone.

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

### Order of the remaining work

Agreed on 2026-12-24, after the multi-tenancy decision. The phases below keep their numbers; this is the order they are done in.

1. **Tenancy design.** Done on 2026-12-24; see "Tenancy design" under "Decisions".
2. **Tenancy foundation**, one small pull request, before part 2 of phase 2. Defined below. It is done now because there are only three tables and a few endpoints to scope; every later phase adds more, and one missed query is a leak between users.
3. **Encryption of secrets**, its own small pull request, before the Google Sheet notifier stores the first Google tokens. Added by the tenancy design. Merged on 2026-12-26 (#84); see "Encryption of secrets".
4. **Phase 2 part 2, then phases 3 and 4**, each built owner-scoped from the start and designed for untrusted users. The support log is built with phase 4.
5. **Phase 5**, relays in the database.
6. **Registration, the users section and roles.** These come last because they need phase 5. Phase 5 can be moved ahead of phases 3 and 4 if multi-tenancy matters more than the history views. What must be in place first is listed under "Before registration opens".

### Tenancy foundation

**All three parts implemented.** Part 1 (users and sessions) was merged in #76 on 2026-12-25, part 2 (the relay id) in #78 and the payload change that followed it in #79 on 2026-12-26; part 3 (ownership and the store) in #80 on 2026-12-26. None is deployed. Together they make everything stored by the console belong to a user, while the admin is the only user.

What it contains:

- **Users table**: id, sign-in name, password hash, whether it is the admin, dates. Filled at startup from `CONSOLE_USER` and `CONSOLE_PASSWORD`, with Argon2id and the parameters under "Authentication".
- **Login with a user name and a password.** The extra field on the sign-in page is the only visible change. `CONSOLE_PASSWORD` needs 15 characters instead of 12.
- **Sessions tied to a user**, replacing the password fingerprint. A changed password deletes them.
- **`owner_id` on notifiers and deliveries**, with the versioned startup migration into new files (see "Migration").
- **An `id` and a `broker` on each running relay**, the id being the name for env relays, with a `RelayId` type. Every key (dedup, watermarks, bridge cursor, in-flight orders, alert cooldowns) is built from the id; nothing changes in behaviour. The IBKR adapter hard-codes `ibkr` in its cursor key today. `GET /relays` returns id, broker and name, so the notifier scope contract changes once.
- **The delivery key gets the owner and the relay id**, in the same rebuild of the table.
- **The owned store and the separate system module**, for both the console db and the deliveries db. For the console db they go in `services/relay_core/console_db/`.
- **An owner on each running relay**, set by the registry (the admin, for env relays). The startup load, `notify()`, live reload and the retry worker take the owner from it (see "Isolation in the store").
- **The isolation tests**, plus tests that fix the flag-off dedup and watermark keys and check that no console file is opened with the flag off.
- **Around it:** the `CONSOLE_USER` check in `_pre_sync_hook`, env templates, generated types, README, and the instruction files with their mirrors.

What it leaves for later:

| Left out                                                                                         | Comes with                         |
| ------------------------------------------------------------------------------------------------ | ---------------------------------- |
| Encryption                                                                                       | Step 3                             |
| Generated relay ids, poller ids, relays in the database, relays started and stopped on their own | Phase 5                            |
| Support log                                                                                      | Phase 4                            |
| Disabling and deleting users, users section, admin settings page, support access                 | Registration step                  |
| The two new login limits (the current per-client one stays), the fair queue, per-user limits     | Registration step, before it opens |
| Alerts to users, trade values out of the logs, public addresses only                             | Registration step, before it opens |

Until phase 5 every relay comes from env, so each id equals its name and all belong to the admin: existing keys do not change.

Done when:

- With the flag off, the existing tests pass unchanged.
- With the flag on, a database from before the pull request opens with its notifiers and deliveries owned by the admin, and nothing is sent again.
- Two users created in a test cannot see, change, test or receive anything of each other's, and removing one owner filter makes a test fail.

If it is too large to review, split it in three: users and sessions, then the relay id, then ownership and the store. The project owner asked for that split on 2026-12-25.

**Part 1, users and sessions: implemented.** Code: `services/relay_core/console/auth/` (sign-in, passwords, sessions), `services/relay_core/console_db/users.py` and `sessions.py` (the tables), the startup call in `services/relay_core/main.py`, the `CONSOLE_USER` check in `cli/__init__.py`, and the sign-in page in `services/console_ui/src/auth/`. Decisions are in "Chosen during the tenancy foundation, part 1".

It covers the first three items of the list above (users table, login with a user name, sessions tied to a user) and their share of "Around it". Nothing is owned yet: notifiers and deliveries have no `owner_id`, and no file is renamed or versioned.

The same pull request reorganised the code (see "Where the code goes" under "Architecture"): the UI folder is renamed `services/console_ui`, the SQL moved to `console_db/`, and the notifier logic the engines use moved to `relay_core/notifier/`. None of that changed behaviour.

Before deploying it: a `CONSOLE_PASSWORD` of 12 to 14 characters must be replaced, or the relay does not start. `make sync` stops on it; `make deploy` does not check (see "Open questions"). The `relays` image gains a dependency, so the deploy must sync files (`make sync LOCAL_FILES=1`), and a local stack must be rebuilt.

What was checked:

- `make lint`, `make typecheck` and `make test` pass (1522 Python tests, 109 UI tests).
- Type safety was checked by breaking it: mypy rejected a sign-in name where a `UserId` is expected, and `tsc` rejected a login request without `signInName`.
- The E2E suite passes (15 passed; the 2 listener tests are skipped as usual). One test was added: an unknown user name is answered like a wrong password.
- **A console db from before this change**, twice: a unit test builds one with the old `sessions` table and a notifier; and the E2E stack's volume, which held a store written by the previous build, was opened by the new image. In both, the admin was created, the notifiers were kept and the old sessions were gone.
- In the `relays` image on the development machine, one Argon2 hash took about 11 ms.

What was not checked:

- **Argon2 on the droplet.** The design asks for the parameters to be measured there. One hash will take longer on its shared CPU than the 11 ms above; how much is not known.
- **Not deployed.** The upgrade of a real droplet's store was not run on a droplet.
- **The sign-in page in a browser.** It is covered by the UI's flow tests only; a password manager filling the new user name field was not tried.
- **Two relay processes starting at the same time** on one store. The admin is saved in one `BEGIN IMMEDIATE` transaction for that case; no test runs two processes.

**Part 2, the relay id: implemented.** Code: `services/relay_core/relay_id.py`, the `id` and `broker` fields of `BrokerRelay`, the key functions of both engines, `dedup/`, `inflight.py`, `health.py` and `notifier/`, the registry and both adapters, the notifier scope (`notifier/records.py`, `console/models.py`, `console/notifiers/routes.py`), `console/relays.py`, and the UI (`services/console_ui/src/notifiers/`). Decisions are in "Chosen during the tenancy foundation, part 2".

It covers the fifth item of the list above. Of the sixth, it does the half that needs no table rebuild: the delivery row receives the relay id. Every relay still comes from env, so every id equals its env name and no stored key changes.

What was checked:

- `make lint`, `make typecheck` and `make test` pass (1551 Python tests, 115 UI tests). The 1522 tests from before pass with no change in what they assert, except three whose contract changed (`GET /relays`, an unknown name in a stored scope, the field error text for an unknown relay).
- The E2E suite passes (16 passed; the 2 listener tests are skipped as usual). One test was added: a scope naming an unknown relay is refused.
- **The literal keys of an env relay are pinned by tests** (`test_relay_id.py`): `ibkr:<execId>`, `ibkr:bt:poll:<key>`, `ibkr:last_poll_ts`, `ibkr:1:last_poll_ts`, `ibkr:bridge_last_seq`, `ibkr:bridge_id`, `outage:ibkr:poller`.
- **Two relays on one broker**, with ids that differ from the broker, go through both engines in tests: each marks under its own id, each sends the same fill once, and both payloads say `ibkr`. The same is checked for in-flight orders, the IBKR bridge cursor, delivery rows, the retry worker's scope check, the live reload and the poll route.
- Eight guarantees were removed one at a time (a key or a scope built from the broker, a payload carrying the id, unknown relays accepted, an env id that is not the env name). A test failed for each.
- The generated TypeScript for the public webhook contract is unchanged; only the console API's types changed.
- **By hand in a browser, on the local stack** (2026-12-25): the project owner went through the notifiers UI and reported that it passed.

What was not checked:

- **No fill from a real broker, and not deployed.** That an existing deployment sends nothing again rests on the pinned keys, not on a run against its databases.
- **A relay whose id differs from its broker in a running relay.** None can be created before phase 5; the tests build them directly.

**After part 2, the payload names the relay: implemented** (2026-12-26). The payload's `relay` field is now `broker`, and `relayId` is new. Code: `notifier/models.py`, the four places the engines build a payload, and the test delivery (`console/notifiers/`). Decisions are in "Chosen after part 2 (the payload names the relay)". This replaces three statements in the list above: both payloads of two relays on one broker now say `ibkr` as `broker` and each its own `relayId`; a payload carrying the id is now required, not refused; and the public webhook types did change.

What was checked:

- `make lint`, `make typecheck` and `make test` pass (1558 Python tests, 115 UI tests), and the E2E suite passes (16 passed, 2 listener tests skipped as usual).
- **`deliveryId` values are unchanged.** Three ids computed by the code as it was before the change are pinned as literals in `notifier/test_models.py`.
- Each of the four places that build a payload was made to send the broker as `relayId`, one at a time, and a test failed for each. The same for a `deliveryId` hashed from the relay id, a changed hash input, and a test delivery that sends the wrong id.
- mypy refuses the old field name, a payload without `relayId`, and a relay id given as `broker`.

What was not checked:

- **No receiver was run against the new payload.** Whatever receives the webhooks of a deployment must read `broker` instead of `relay` from the same deploy on.
- **Not deployed**, and no fill from a real broker.

**Part 3, ownership and the store: implemented** (2026-12-26). Code: `services/relay_core/owner_id.py` and `versioned_db.py`; the owner-bound stores `console_db/notifiers.py` (`OwnedNotifiers`) and `deliveries/store.py` (`OwnedDeliveries`), with `deliveries/all_owners.py`; the two `migration.py` modules and `prepare_console_dbs()`, in `console_dbs.py` since the encryption pull request; the owner on `BrokerRelay`, on a notifier and in `notify()`; `notifier/relay_scope.py`; the retry worker; the registry; and the console routes (`console/notifiers/routes.py`, `console/relays.py`, `console/auth/middleware.py`). Decisions are in "Chosen during the tenancy foundation, part 3".

It covers the rest of the list above: `owner_id` on notifiers and deliveries, the delivery key, the owned stores and the separate module, an owner on each running relay, the versioned migration into new files, and the isolation tests. Nothing visible changes: the admin is the only user and owns everything. The console API and its generated types are unchanged.

Against "Done when":

- **Flag off.** The existing tests pass with what they assert unchanged, with two exceptions in their setup. The fake notifiers of `notifier/test_notifier.py` now say that nobody owns them (`MagicMock(owner_id=None)`, 19 places), because `notify()` compares a notifier's owner with the relay's and a bare mock's attribute equals nothing. And one test now expects `load_relays(None)` where it expected `load_relays()`. A new test runs a relay with the flag off (load, API, a poll that sends and marks) and checks that neither database file is opened.
- **A database from before opens with everything owned by the admin, and nothing is sent again.** Tested on files built in the two shapes that exist (before users, and with users), and run once for real: the local development volume held a `console.db` and a `deliveries.db` from part 2, and the relay made both new files from them at its start, with the notifier and the delivery row owned by the admin, the admin's id and sessions kept, and the checksums of the two old files unchanged.
- **Two users cannot see, change, test or receive anything of each other's.** `console/test_isolation.py` tries every console route with two users. Removing an owner filter makes a test fail: see below.

What was checked:

- `make lint`, `make typecheck` and `make test` pass (1676 Python tests, 115 UI tests), and the E2E suite passes (16 passed, 2 listener tests skipped as usual).
- **27 guarantees were removed one at a time, and a test failed for each**: the owner filter of each statement of the two stores, the relay in the delivery key, the owner comparison in `applies_to_relay`, the live reload limited to one owner, the check in `notify()`, the owner passed at each of the four places an engine calls `notify()`, the retry worker's lookup and write for the row's owner, the three route checks, the owner the registry sets, the adoption of the waiting notifiers, and the refusal of another schema version. The replay path of an owned relay had no test; it has two now.
- mypy refuses a user id, a notifier id from the URL and a relay id where an owner is expected.
- A route registered without a two-user case, a public store method without a statement check, and a table that is neither owned nor global each fail a test.

What was not checked:

- **Not deployed.** The migration ran on the local development volume only, not on a droplet.
- **Two relay processes starting at the same time.** One makes the copy under a lock on the directory while the other waits; the test of that uses two threads, not two processes.
- **A process killed in the middle of the copy.** The tests fail the upgrade step and leave a working copy behind; none kills a process.
- **Two users in a browser.** Nothing in the product creates a second user, so the UI was only run as the admin, through its existing tests.
- **A large old file.** The copy holds one transaction for the whole upgrade; the local files were under 100 KB.

### Encryption of secrets

**Implemented** and merged in #84 on 2026-12-26; not deployed. Decisions are in "Chosen during encryption". Code: `services/relay_core/encryption/` (the key file, the keys derived from it, the format of a value); `console_dbs.py` (what a start does, in order), `stored_keys.py` and `previous_key_check.py`; the stores and the `migration.py` and `all_owners.py` modules of `console_db/` and `deliveries/`; `dedup/hashed_book_trade_keys.py`; `versioned_db.py` (upgrade steps, removal of readable data). In the CLI: `cli/encryption_key.py`, `cli/encryption_key_files.py` and, shared with `ibkr_bridge`, `cli/core/secret_files.py`.

With the flag off nothing changes and no key is needed. The console API, its generated types and the UI are unchanged.

What was checked:

- `make lint`, `make typecheck` and `make test` pass (1828 Python tests, 115 UI tests), and the E2E suite passes (18 passed, 2 listener tests skipped as usual). Two of its tests are new: a notifier's secret, header value and URL are searched for in the database files inside the container, and the check behind `FINISH=1` is run there. Both were shown to fail when the guarantee is broken. mypy was shown to fail on a wrong type in the new code.
- **56 guarantees were broken one at a time, and a test failed for each**: 34 in the relay (a value moved to another owner, row or field, a wrong key accepted, readable data left in a file, a legacy file deleted too early, …) and 22 in the CLI (another key on the droplet accepted, an SSH failure taken for "no key", a key overwritten, the previous key deleted while still used, …). One in the relay was missed at first; its test was added.
- On the E2E stack, in containers: a version 1 database upgraded with no readable webhook secret left in either file; a wrong key and a missing key each stop the start; a complete key change; the relay with the flag off and an empty key directory; and the README's steps for a lost key.
- macOS's `rsync` with `--delete` leaves the key directory of the receiving side alone.

What was not checked:

- **Not deployed.** The push of the key, the comparison with the droplet, `make deploy`, `make resume` and `FINISH=1` on a droplet were tested with SSH replaced; only the shell command that reads the droplet's key was really run, on a development machine.
- **The migration of a real `console.db` with this version.** It is tested on files built by the tests. The volume of the local development stack was not started.
- **A process killed in the middle of a start.** The tests make a step fail; none kills a process.
- **A disk that was read back.** The files were searched for the old values, not the blocks the file system had freed.

### Removing the upgrade code

**Merged** (#91, 2026-12-28), not deployed. Nobody uses the web console yet and no console db is in production, so the project owner decided that a database file of an earlier version is deleted, not converted. Removed: the upgrade steps from version 1 of both files, the copy of `console.db` and `deliveries.db`, the adoption of their notifiers by the admin, and the only code that accepted a readable value where an encrypted one is expected. What "Chosen during the tenancy foundation, part 3" and the two parts above say about the migration describes what was built then.

- The relay refuses a file of another version, or one with tables and no version. The message says to delete it and what that loses.
- The key check and the key change are unchanged.
- The `deliveries_meta` table is gone: only the copy used it. The deliveries db stays at version 2, because a file that still has the empty table reads the same.
- A `console.db` or `deliveries.db` left next to the current files is no longer looked for or reported. The one on the droplet was deleted by hand on 2026-12-28.

What was checked: `make lint`, `make typecheck` and `make test` pass (1896 Python tests, 115 UI tests, 105 sandbox tests), and the E2E suite passes (70 passed, 2 listener tests skipped as usual). 12 protections were broken one at a time and a test failed for each: another version or no version accepted, a readable value accepted, a value or a key name left out of the key check or the key change, readable data left in a file. Not checked: a start on the local development volume, and a deploy.

### Before registration opens

- Everything in "Tenancy design" that is not in the foundation or the encryption pull request. "Ownership of data" is included: deleting and disabling a user must work. **Deleting a user must first disconnect each of their Google accounts** through `GoogleConnections.disconnect`, or RelayPort's access stays at Google.
- **Upgrade steps for the database files.** Today a file of another version stops the start and must be deleted. From the first release whose data must be kept, every schema change needs a step that brings the previous version to the new one.
- **No webhook or bridge URL in the logs.** Done for webhooks of the console by the encryption pull request. Bridge URLs come with users' relays (phase 5).
- **The Google Sheet notifier's JavaScript runs in its own container**, not only its own process: a process in the relay's container shares its files and network and can read the relay's environment. No network, a read-only file system, a system user of its own for each run without any capability, and limits on memory, CPU and processes. The interpreter has no access to the host (QuickJS compiled to WebAssembly is the candidate), each run starts fresh and is never shared between users, the result is checked (an array of a limited number of plain values), and a run is stopped after a fixed time. Nobody but the admin uses that notifier before this exists. Designed: pull request 2 of part 2 of phase 2.
- **The limits and the hard stop of the Google Sheet notifier**: pull request 8 of the same part.
- **Google's brand verification**, after the console has its own host name. It needs a public home page and the privacy policy. With it: help on managing and deleting the data, and the Limited Use statement.
- **Backups**: one backup of all database files taken together, a tested restore, and a rule for how long a deleted user's data stays in backups. Today there is none: losing the droplet loses every user's credentials, and losing only the dedup volume makes every relay send its trades again.
- **Two-factor sign-in for the admin, Turnstile, and the console's own host name.**
- A load test that confirms or corrects the starting limits.
- The open questions marked "before registration" are settled.

### Phase 0 — Backend foundations

**Implemented.** Code: `services/relay_core/console/` plus the notifier refactor in `services/relay_core/notifier/`. No UI. Everything here is exercised with `curl` and tests.

- Typed notifier configs and the env builder (see "Notifier refactor").
- Console db, the one-time import, and live reload.
- Session auth.
- The notifier, test-send and relay-name endpoints.
- Models exported through `make types`.
- Unit tests next to each module, plus E2E coverage of the new endpoints.

Done when: with the flag off, existing behaviour and tests are unchanged; with the flag on, a `curl` change to a notifier redirects the next trade without a restart.

### Phase 1 — Console shell and notifiers UI

**Implemented.** Code: `services/console_ui/` (UI, image), `infra/caddy/sites/console.caddy`, the `console` service in `docker-compose.yml`, and the build-and-ship hook in `cli/`.

- `services/console_ui/` and its Dockerfile.
- Compose service, Caddy snippet, and the routed-service checklist (see "Repo checklist").
- The CLI build-and-ship hook, mirrored in `ibkr_bridge`.
- Login screen, header-only shell, notifiers table, and the drawer with add / edit / delete / enable / test-send for Webhook.

Done when: an operator can log in on the public domain and manage webhook notifiers end to end, on desktop and on a phone.

How it was checked: unit and flow tests (Vitest), the E2E suite, and a headless-browser run of the whole flow (sign in, add with a test delivery, edit, pause, delete, log out, at desktop and phone widths) against the real image behind a real Caddy loaded with the repo's snippets. A deploy to a droplet was not part of those checks; the project owner did it on 2026-12-21 with the steps in "First rollout to a droplet" under "Build and deploy", and it worked as expected.

### Phase 2 — Deliveries db and Google Sheet notifier

**Part 1, the deliveries db: implemented** and merged in #74 on 2026-12-23; not deployed. Code: `services/relay_core/deliveries/`, the recording in `services/relay_core/notifier/__init__.py`, and the "Last delivery" column in `services/console_ui/src/notifiers/`.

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

**Part 2, the Google Sheet notifier: pull requests 1 (#85), 2 (#86), 3 (#92) and 4 (#94) merged, 5 built, 6 to 8 not started.** What it does is under "Google Sheet notifier" and how it is built under "Chosen for the Google Sheet notifier", both in "Decisions". It is eight pull requests, in this order. Each can be merged on its own: until the seventh, nothing new is visible in the console, and until registration opens only the admin can use it.

| Pull request | What it contains | Left for later |
| --- | --- | --- |
| 1. Make room for a second type | The webhook code split from what every notifier shares, with nothing visible changed: records, API models as unions, `type` required in a patch, the form split into a shared part and the webhook fields. A failure says itself whether to try again at once and whether to try again later, instead of `notify()` testing for `httpx` errors | The second type itself, the type picker |
| 2. The container that runs the user's code | A new service, `services/user_code_sandbox/` (Node, QuickJS): one process per run, the limits, the hardened container, the socket. Its Compose profile, active only when Google is configured. The relay's client for it, with its size and time limits. Tests that attack it, run against the real container, and its memory measured on Linux | Any use of it |
| 3. Google accounts | Settings and their checks in the CLI, the sign-in with its `state` and PKCE, `google_connections` (console db, next schema version), refresh, disconnect, the file check and the tab list, the limits on sign-ins and tab lists. The new table is covered by the key check and the key change, with a test that fails for any encrypted column that is not. Tested against a fake Google. **By hand, with a real client:** append a row to a picked file, PKCE with the picker, revoke and reconnect, a deleted and a protected tab | Every screen, the return page included |
| 4. Latest trade and preview | The latest trade per relay and source (deliveries db, next schema version, covered by the key check and the key change), the relay's setting that turns it off, its route, and the preview route with its limits: the latest trades and the samples through the container | The screen |
| 5. The queue | The `waiting` state (deliveries db, next schema version), the worker, turns between users, parts and their progress, how long a trade is kept, the limit per user, the emails, the numbers per run and of the whole queue with the alert. Tested with a notifier made for the tests; webhooks behave as before. The rule in the `CLAUDE.md` files and their mirrors | Any use of it. Showing the numbers in the console (phase 5) |
| 6. The notifier | Settings and record, the chosen file and tab, the names of the notifiers a disconnect stops, asking for the files again when reconnecting, the email when Google ended a connection, building the rows, the write to Google, which failure means what, the direct send for 0 days, preliminary fills, the debug inbox, the test row, the size limits, the limit on saves, the engines' email about errors that no notifier can carry. The API accepts the type when Google is configured | The type picker and the form, the shared quota, the hard stop |
| 7. The screens | Showing the notifiers a disconnect stops, the type picker, the sheet form with the popup, the return page, the tab dropdown, how long trades are kept, the relay's setting for the latest trade, the code box and the preview, the Google accounts section, "Reconnect Google" | A code editor |
| 8. Limits and stops | The guaranteed and shared writes, rows per hour, the hard stop with its emails | Changing the limits in the console |

Pull requests 1, 2 and 3 do not depend on each other. 4 needs 2; 5 needs 1, and comes after 4 because both change the deliveries db; 6 needs 2, 3 and 5; 7 needs 4 and 6; 8 needs 6. The eighth must be merged before registration opens, not before the admin uses the notifier.

**Each one is merged into `main`**, not into a feature branch (agreed on 2026-12-26). CI runs only for `main`, nothing is visible before the seventh, and small reviews find more than one large one at the end. The whole feature is still reviewed twice, by comparing `main` with the commit before pull request 1:

1. After pull request 7, before a real Google account is connected: the whole path from a trade to a row, by one reviewer for Google's sign-in and APIs and one for security.
2. After pull request 8, before registration opens: the limits, the separation between users, and hostile code.

**Pull request 1, room for a second type: merged** (#85, 2026-12-26), not deployed.

What was built:

- **`notifier/webhook/`** holds everything only a webhook has: the notifier (`notifier.py`), its stored settings and secrets (`settings.py`) and its record (`record.py`). At the root of `notifier/` stays what every type shares, with a `BaseNotifierRecord` (`base_record.py`) and the debug inbox address (`debug_inbox.py`). A notifier that env can define extends `EnvBuildableNotifier`; the Google Sheet one will not.
- **A failure says itself whether to try again** (`NotifierSendError` in `notifier/base.py`): `can_retry_now` for the attempts within one dispatch, `can_retry_later` for the listener's backoff and the queued retries. For a webhook the two are always equal.
- **The API models are unions told apart by `type`**, with one member today. A patch must name the type, and it must be the stored one. `console/notifiers/parsing.py` keeps the field paths of validation errors as they were (`settings.url`): Pydantic puts the name of the union's member in front of them.
- **The form is split**: `NotifierForm.tsx` and `form.ts` hold the shared part, `notifiers/webhook/` the webhook's fields, texts, validation and payloads.
- No change to the database schemas, the public webhook contract, Compose, or `cli/core`.

What changed for a caller of the console API:

- A `PATCH`, or a test of a saved notifier with a body, that does not name the type gets a `400` with a `type` field error. **A console tab that was open during the deploy must be reloaded before it can save.**
- A create request with a wrong or missing `type` reports that error alone, where it also listed the errors of the other fields: without the type, the server does not know the fields.
- A body that is not a JSON object is answered "Input should be a valid dictionary", without the name of an internal class.

What was checked:

- `make lint`, `make typecheck` and `make test` pass (1854 Python tests, 115 UI tests). Every test from before is still there except one, which stated the opposite of the new rule (a `type` in a patch was refused). The others changed only in imports, in the `type` added to patches, and in mocks that now raise `NotifierSendError` where they raised an `httpx` error.
- The E2E suite passes (18 passed; the 2 listener tests are skipped as usual).
- **Tests of what a webhook does for each outcome** (answers, timeouts, network errors, unexpected errors) were written against the old code and run unedited on the new code.
- **The old and the new code were given the same input and compared**: 204 API requests, whose answers differ only in the last two points above (the patches sent to the new code had the `type` added); the 32 webhook requests they sent, the 31 stored notifiers and the database schema, all identical; and the notifier list and the add and edit forms in 32 states (empty, invalid, filled, tested, saved, with and without debug mode), whose HTML is identical.
- A console db written by the old code opens in the new one and gives the same notifiers.
- **15 guarantees were removed one at a time, and a test failed for each**: among them the two retry answers swapped, an unexpected error retried, the union's member name left in an error path, a patch without `type` accepted, and the on/off switch not sending the type.
- Type safety was checked by breaking it: with a second type added to the unions, mypy fails in the places that pick by type (building the notifier, creating, the API view) and `tsc` in the drawer, the list's destination and the type labels. `tsc` refuses a patch without `type`. mypy does not cover two places: a type forgotten in `record_from_row`, which picks by the stored text, is refused when its row is read, and one forgotten in `apply_patch` gets a `400` for every patch.
- The built `relays` image holds the new package, and its modules import without the source mounted.

What was not checked:

- **A second type for real.** The unions were tried with two members in tests only (`console/test_api.py`) and in the type check above. The split is proven by pull request 6.
- **The forms in a browser.** Their HTML was compared in the test environment, which does no layout.
- **No fill from a real broker, and not deployed.**

**Pull request 2, the container that runs the user's code: merged** (#86), not deployed. Its memory was measured on a droplet of 512 MB, see "The memory of the container" below.

What was built:

- **`services/user_code_sandbox/`**: a main process that takes requests on a Unix socket and never runs a user's code, one process per run, and in it one engine per trade. Node 26 and `quickjs-emscripten` 0.32.0. The protocol and the rules are in its `CLAUDE.md`.
- **One run at a time, and deliveries before previews, are enforced in the container.** A relay that restarts would forget the run it had started. A running preview is not interrupted for a delivery. At most 8 deliveries and 4 previews wait; the next one is refused.
- **The main process reads only whether a request is a delivery or a preview.** The rest is read in the process of the run.
- **Every run has a system user of its own.** Linux refuses it any access to another run, to the requests that wait in the main process, and to the socket. It can write nowhere. **The main process checks this at every start**, on the kernel it really runs on, and refuses to run any code when it does not hold.
- **A run over its time is killed with everything it started**, and the next one starts when nothing of its system user is left. If something is still there after 2 s, the container stops and Docker starts it again. A client that closes its connection cancels its run.
- **The relay's client**, `relay_core/user_code_sandbox/`: one deadline for the whole exchange (25 s for a delivery, 15 s for a preview), and strict checks of the reply.
- **The Compose service** with a profile of its own, active when the console is on and `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` are both set. Pull request 3 added the other checks of these settings. The local and E2E stacks always start the container.
- **Its image installs two locked packages with `npm ci` where it is built**, the droplet included, without install scripts. The rule that the droplet builds nothing is now about the console's bundle only.
- **CI attacks the real container** in a job of its own (`make user-code-sandbox-attack`), which needs no secret and starts no relay, for every pull request and once a week. The rest of the E2E suite still does not run in CI.
- No change to `cli/core`, the database schemas or the public webhook contract.

What was found on the way:

- **`setMemoryLimit` of the engine's package does not limit the total** (its issue 271): code that kept allocating got past it. The engine now gets a WebAssembly memory of fixed size.
- **The memory of an engine is only given back by a garbage collection**, so a run asks for one after each trade. Without it, the process of a run that fills 25 engines peaked at about 165 MB instead of 120 MB (files of Node that the kernel can drop included), and 4 of 8 were killed at a limit of 128 MB.
- **The engine has a known memory bug that a user's code can reach** (its issue 285), without a release that fixes it. What it corrupts is the engine's own memory. This is why everything that leaves the engine is checked again outside it.
- **A process that a killed run leaves behind keeps an entry in the process list** until something collects it, and entries count towards the container's limit. The container has an init process for this (`init: true`).
- **Ubuntu refuses to open the memory of another process even to the same system user** (its Yama setting); Docker on a Mac does not. The test that shows what the separate system users add therefore leaves that attempt out of its comparison.
- **`/dev/shm` stays writable in a read-only container** unless `ipc: none` is set.
- **A full queue of large requests stopped the main process**, without any hostile code: it parsed and kept 13 requests of 1 MB in its 32 MB of JavaScript memory. Found on the droplet. This is why it no longer reads them.
- **The kill priority is not absolute.** With a limit of 96 MB on the Mac, the main process was killed in one of two tries; at 128 MB, in none of four. Docker then starts the container again, and the run counts as a failure of the container, not of the user's code.

**The memory of the container** was measured on 2026-12-27 on a DigitalOcean Basic droplet (`s-1vcpu-512mb`, x86_64, 458 MB usable, 2 GB of swap from `cloud-init.sh`, Ubuntu 24.04, kernel 6.8, Docker 29.10). Next to it ran Caddy, the relay, the console, the market data and the debug containers, while the console page and the sign-in were requested. Each limit got two rounds of ordinary and hostile code, then a full queue of requests of 1 MB:

| Limit | Peak | Runs | Killed for memory | Least memory available on the droplet | Most swap in use |
| --- | --- | --- | --- | --- | --- |
| 96 MB | 96 MB | Failed in the full queue: one killed, three without an answer in 60 s, three over a time limit | 1 | 73 MB | 318 MB |
| 112 MB | 112 MB | As expected | 0 | 85 MB | 319 MB |
| 128 MB | 128 MB | As expected | 0 | 99 MB | 310 MB |
| 160 MB | 142 MB | As expected | 0 | 98 MB | 321 MB |
| 192 MB | 142 MB | As expected | 0 | 105 MB | 317 MB |

- **The limit is 128 MB.** At most 93 MB of the peak cannot be dropped; the rest is files that the kernel reads again when it needs them. More memory made nothing faster.
- **Idle, it used 37 MB** a minute after its start, 24 MB of it not files; after the measurements, 69 MB and 41 MB.
- **A droplet of 512 MB is enough, with its swap file.** The console page took at most 0.7 s and a sign-in at most 1.3 s during the attacks. Up to 321 MB of swap was in use, so a droplet without that file would be too small.

What was checked:

- `make lint`, `make typecheck` and `make test` pass (1958 Python tests, 115 UI tests, 105 tests of the container's code).
- The E2E suite passed with the attack tests in it (70 passed; the 2 listener tests are skipped as usual).
- The attack tests also passed on the droplet (52 passed), and the check at the start of the container passed on its kernel.
- **The CI job** (`user-code-sandbox-attack`) ran on the pull request and passed, as did the job of the other tests.
- **The attacks**: an endless loop, a runaway regular expression, endless recursion, excessive memory use in three ways, hostile results (getters, proxies, huge and nested values), a way out to the network, the files, the environment and the processes, something left behind for the next run, one run that tries to read, change, stop or outlive another or to use the socket, and a container that answers too slowly, too much, with garbage or not at all.
- **107 protections were removed one at a time, and a test failed for each**: 36 against the real container, 71 in the tests of its code and of the relay's client. The collection between trades was first missed by the tests and got one of its own.
- Type safety was checked by breaking it, in the container's code, the relay's client and the attack tests.

What was not checked:

- **Memory with a real broker connected.** The droplet had no broker adapter loaded, and one user.
- **A full queue can take longer than the relay waits**, which is 25 s for a delivery and 15 s for a preview. Measured on the droplet with one run going on, 8 deliveries and 4 previews waiting, each with 25 trades (325 in all). With ordinary trades (9 KB for 25), the last delivery was answered after 18 s and the last preview after 26 s. With trades of about 37 KB each (1 MB for 25), it was 31 s and 44 s. The queue of pull request 5 must send a delivery that got no answer again later.
- **The E2E suite and the droplet after the changes that followed the code review.** The E2E suite, the attack tests on the droplet and the CI job ran before them. The changes are: code that closes the function it is put in, how the relay counts code that holds half of a surrogate pair, what the relay keeps of a refusal, a run that could not be started, `Intl`, and a delivery's reply with a result after a failed trade. They were checked with `make lint`, `make typecheck` and `make test`, by removing their protections, and with the attack tests on the Mac (52 passed). CI runs the attack tests again for every push to the pull request.
- **A run that was cut off for no known reason.** Once, a test's run of 1.3 s ended after 14.9 s as over its time, about a minute after Docker's virtual machine had started on the Mac. 34 repeats passed. Probably a pause of the whole machine; not proven. Something like it happened once more, in the first run of the attack tests after the changes that followed the code review, right after the images were built: deliveries of 908 KB, which take 1.3 s, ran out of their 10 s, and the tests behind them found the queue full. The same test alone and a second run of all the tests passed.
- **Code that escapes the engine.** The tests act as such code from inside the container; no escape was found or tried against the engine's memory bug.
- **Deploying it with the CLI**: the image was built and started on the droplet by hand, and the CLI's profile was only checked by unit tests.

**Pull request 3, Google accounts: merged** (#92, 2026-12-28), not deployed. API only: no screen, no return page, no notifier, and nothing in the product writes to a sheet.

What was built:

- **`services/integrations/google/`**, outside `relay_core`: the requests to Google (one deadline and one size limit each), the sign-in, tokens, the file check, the tab list, and the rules of a connected account. Its `console/` package: the routes, the sign-ins under way, and a small thread pool of its own for the calls to Google, so that slow answers cannot hold the threads the engines use.
- **The core does not import it.** `main.py` builds an `Integration` (its endpoints and background jobs) and passes it in; a test fails when another core module imports `services/integrations/`. The table and the API models stay in the core: the owner checks and the key change cover every table from one place, and the console has one contract.
- **Five routes** under `/console/api/google`: `sign-in`, `sign-in/complete`, `connections` (list, disconnect) and `connections/{id}/sheets/get-tabs`.
- **`google_connections`**, console db version 3. The refresh token, the email address and Google's id are encrypted. There is no upgrade step: a file of version 2 must be deleted.
- **`CONSOLE_PUBLIC_URL`**, required as soon as a Google client is set, without a default. The relay does not start and `make sync` stops when it is missing or wrong, or when only one half of the client is set.
- **One lock per Google account**, not per connection, around every refresh, sign-in and disconnect. The lock was planned per connection; two users can connect the same account, and Google treats their tokens as one grant. A sign-in that began before a revocation ended is refused, because the revocation may have ended its tokens.
- **A connection that cannot be decrypted is deleted at the start**, with an email to the host. A notifier that cannot be decrypted still stops the start.
- **`test_encrypted_columns.py`** lists every column of both databases as readable or encrypted. It fails for a column nobody listed, and for an encrypted one that the key check or the key change does not cover.
- **The logs leave out the query and the referrer of every address**, in both Caddyfiles and in the relay's access log, because Google's way back holds a code. In shared mode the host project's Caddyfile needs the same block, by hand.
- **`scripts/google_sign_in_check.py`**, the test by hand below.
- No change to `cli/core`, the deliveries db or the public webhook contract.

**What the real Google answered** (by hand on 2026-12-28, with a web client of a development project):

| Question | Answer |
| --- | --- |
| PKCE with the picker | Works. A wrong verifier is refused (`invalid_grant`), and the code is then used up |
| The same code twice | Refused (`invalid_grant`). The tokens it gave the first time keep working |
| The code in the address | Always in the query. `response_mode=fragment` is ignored with the picker, hence the log filters |
| Writing to a picked file | Works |
| A file that was never picked, or was deleted | Drive answers `404 notFound`, Sheets `404 NOT_FOUND` |
| A file in the bin | Drive reports it as trashed. **Sheets still accepts rows for it**, so our own check is needed |
| A file the account can only view | `canEdit` is false, and a write is refused with `403 PERMISSION_DENIED` |
| A deleted tab | `400 INVALID_ARGUMENT`, "No grid with id" |
| A protected tab | `400 INVALID_ARGUMENT`, "protected cell or object". **Only the message tells it from a deleted tab**: pull request 6 must read the tab list to know which |
| Revoking | Effective at once |
| Signing in again after revoking, without the picker | The file picked earlier could be read and written again |
| A tab turned into a table | A row appended by tab id lands below the last row with data. The table does not grow |

What was checked:

- `make lint`, `make typecheck` and `make test` pass (2082 Python tests, 115 UI tests, 105 sandbox tests), and the E2E suite passes (75 passed, 2 listener tests skipped as usual). Five of the E2E tests are new. They run without a Google client.
- Type safety was checked by breaking it: an owner and a connection id swapped in two places, and a wrong column name, each fail in mypy. So do the wrong objects passed to the core.
- **81 protections were removed one at a time, and a test failed for each**: among them the checks of the `state` (unknown, used, expired, another session, another user), the scope, each reason to refuse a file, the owner in every statement, the revocation while another user has the account, each kind of failure of Google, the limits, each encrypted column in the key check and the key change, and the rule that the core imports no integration. The first run missed four; three tests were added or corrected, and one removal had not really removed anything.
- **The product's own code against the real Google**, by hand on 2026-12-28 with the local stack and a development client: signing in and picking a spreadsheet, listing the account, reading its tabs, and disconnecting. The calls were made from the browser's developer tools, because there is no screen yet.
- **The Caddy filters**, in both real containers with requests that fail: no code, `state` or referrer in the log.
- Two bugs were found by the tests on the way: starting many sign-ins dropped the newest instead of the oldest, and a cancelled request gave its place in the queue back while its call was still running.

What was not checked:

- **Reconnecting, and every refusal, against the real Google with the product's own code.** They were tested against a fake Google that answers as the real one did.
- **A shared drive**, an account of a Google Workspace whose administrator restricts apps, and a real quota error.
- **The weekly refresh over a real week**, and what Google does after six months.
- **The filter in the Caddyfile of a host project**, in shared mode.
- Deploying it.

**Pull request 4, latest trade and preview: merged** (#94, built on 2026-12-28), not deployed. API only: no screen, no queue, no notifier.

What was built:

- **`deliveries/latest_trades.py`**, two tables in the deliveries db, now version 3: the latest trade per owner, relay and source, encrypted and at most 32 KB, and whether a relay keeps them. There is no upgrade step: a file of version 2 must be deleted.
- **`deliveries/latest_trade_recorder.py`**: `notify()` puts the trades in a queue of 32 payloads and goes on. One thread selects the latest per source, encrypts and writes. A full queue, a trade that is too large or a db that cannot be written loses the latest trade, never the delivery.
- **The setting is read by the statement that writes**, so a trade that is being recorded while the user turns the keeping off leaves nothing behind.
- **At a start**: made-up trades are deleted, one that cannot be decrypted is deleted and logged, and so are those of the admin's relays that are no longer loaded (their setting stays).
- **Three routes** under `/console/api`: `GET /sandbox-code/preview-trades`, `POST /sandbox-code/preview` and `PATCH /relays/{id}`. The word "sandbox" is in the name because "code" alone could be any code (project owner).
- **A preview has threads of its own**, 5, as many as the container takes, and one per user. The queue made for Google's calls does this for both, and moved to `console/call_queue.py`.
- **Four samples**, invented, with the `raw` that the adapters really give: a test in the package of each adapter parses it and compares.
- **The `add-relay-adapter` skill** now covers what a new broker needs today, the sample trade included, and a rule in the root `CLAUDE.md` says to keep it so.
- No change to the container, to `cli/core` or to the public webhook contract.

What was checked:

- `make lint`, `make typecheck` and `make test` pass (2215 Python tests, 115 UI tests, 105 sandbox tests).
- **67 protections were removed one at a time, and a test failed for each**: among them the owner in every statement, the place each value is tied to, the size limit, the setting read while a trade is recorded, made-up against real trades, the overwriting of what is deleted, the queue that never waits, every limit, the answers that must not be cached, and each text that must stay out of the logs. The first run missed ten: tests were added, and one condition that could never matter was removed.
- Type safety was checked by breaking it: an owner and a relay id swapped, the code and the owner swapped, the wrong kind of trade given to the sandbox client, and two wrong names each fail in mypy.
- The E2E suite passes (79 passed, 2 listener tests skipped as usual). Four of the tests are new (`test_sandbox_code.py`): the session check, a latest trade stored encrypted and deleted when turned off, a preview through the real container, and code that does not parse, fails on one sample or runs out of time, with a search of both containers' logs.
- **By hand on the local stack** (2026-12-28), with `make fake-fill` and `curl`: the project owner signed in, listed the latest trades and ran a preview.
- `make user-code-sandbox-attack` passes on the Mac (52 tests). One of them expected the general error where the client now names the cause (`SandboxTooSlowError`), and was corrected.
- Two threads that create the same new database file at the same moment can get "database is locked" (626 of 3,000 tries), but never on a file that exists (0 of 15,200). The start creates the file before anything else runs, so a delivery never meets it.

What was not checked:

- **A latest trade from a real broker.** The tests use the sanitized fixtures and made-up fills.
- **Previews on the droplet**, next to real deliveries. The container was measured there in pull request 2 and did not change.
- Deploying it.

**Pull request 5, the queue: built** (2026-12-28), not merged, not deployed. No notifier uses it: nothing new is visible, and webhooks behave as before.

What was built:

- **`notifier/queued_notifier.py`**: what a notifier that uses the queue says about itself (`QueuedNotifier`), with its two kinds of failure and "not now". `notify()` got `send_kind` (regular, replay, preliminary).
- **`deliveries/trade_queue/`**, a package of its own: the tables, one owner's rows (`OwnedTradeQueue`), the jobs over every owner's rows, what `notify()` does with the queue, the worker (four threads), the upkeep thread (every minute), the emails, the turns and the numbers of the runs of users' code, and what a save or a deletion of a notifier does.
- **The deliveries db is at version 4**, without an upgrade step: a file of version 3 must be deleted. `deliveries` got `replay_id` in its key and the columns of a waiting delivery. New tables: `trade_queue_parts` (trades encrypted), `trade_queue_seen_trades`, `trade_queue_notifiers`, `trade_queue_emails`, `user_code_runs`. The waiting parts and the owner's error detail are in the key check and the key change.
- **`notify()`**: other notifiers first, then direct sends, then one commit for every queued notifier, then the webhook retries as before. A queue that cannot be read or written raises `TradesNotQueuedError`, and the host is emailed.
- **The engines** say when a send is a replay or preliminary, and try the mark three times (`dedup.mark_with_retries`). The poll loop and the fake-fill route know the new error.
- **`main`** starts the queue with the web console on and handles the stop signal: no new write, 8 s for those going on, then the process ends. With the console off nothing changed.
- **The sandbox** answers with the time a request waited in front of its reply, written by the supervisor. The relay reads it strictly and never believes more than the exchange took. The deadline of a delivery run is 30 s.
- **`send_alert()` says what became of the alert** (sent, not configured, suppressed, failed), so that the queue does not forget an email that was not sent.
- **The console's summary** shows a waiting delivery that failed as being retried. No model of the API changed, so the type packages were not regenerated.
- **The rule "never queue a retry when every notifier failed"** has its exception in both `CLAUDE.md` files and their mirrors. README, `CONTRIBUTING.md` and `docs/ARCHITECTURE.md` describe the queue.
- No change to `cli/core`, so nothing to mirror in `ibkr_bridge`.

What differs from "How the queue is built":

- **The hash of a trade is not keyed** (see that table).
- **A webhook's `retrying` row is not committed in the queue's transaction**, as the review suggested. It stays as it was, after the queue's commit. A crash between the two leaves the fills unmarked; the re-send skips the queued notifier and sends the webhook again, which is the behaviour webhooks already had.
- **Previews do not take the turn that delivery runs take.** They keep their own queue of the console.
- **Nothing calls `run_code_for_delivery` or counts a direct send without an answer yet**: the function and the column are there for pull request 6.

What was checked:

- `make lint`, `make typecheck` and `make test` pass: 2,578 Python tests (363 new), 115 UI tests, 111 sandbox tests (6 new). The existing webhook tests pass unedited.
- **The relay's tests also pass on the image's versions**, Python 3.11.18 and SQLite 3.46.1 in a Linux container (1,730), the crash tests included. Locally they ran on Python 3.14 and SQLite 3.51.3.
- **Killed processes.** Nine tests run a step in a child process that kills itself with SIGKILL at a chosen point, then start again: before and after the commit to the queue, while the code runs, after "about to send", between the write and its record, after the record, during expiry. The results are those of the crash table: a part is written twice only in the one case named there, three times at most, and three kills before a request leaves give up a part that was never written.
- **209 protections were removed one at a time, and a test failed for each.** The first run missed 15: 13 tests were added, one removal had not removed anything, and two conditions that another one covered got a test of their own. Three more were removed from the sandbox's supervisor by hand.
- **Three bugs were found by the tests on the way**: a deleted part stayed in the database file on any connection that had not asked SQLite to overwrite what it deletes (the image does by default, this Mac does not); giving up a part delayed the other parts of its delivery; and a notifier whose hold had just ended counted as late since it was queued.
- Type safety was checked by breaking it eleven times: an id of the wrong kind, each literal that does not exist, a part written as something it was not built as, a webhook recorded as waiting.
- The E2E suite passes (79 passed, 2 listener tests skipped as usual), with the queue started in the real container. `make user-code-sandbox-attack` passes (52).
- **By hand, in the real container**: `docker stop` ends the relay in 0.13 s with exit code 0. Before, it was killed after 10 s with 137.

What was not checked:

- **A real notifier.** Everything ran with the notifier of the tests: no user's code, no Google, no real slow destination.
- **A stop while a write is going on, in the real container.** It is tested with threads, not with Docker.
- **Load.** The turns between users are tested with a few owners; the numbers for 49 slow users are arithmetic.
- **The emails through the real email service**, and the alert when the queue is late on a real deployment.
- **The local stack and the droplet.** The local stack's deliveries db is of version 3 and must be deleted before it starts again.
- Deploying it.

### Phase 3 — Trades history

- Table of the latest trades and a detail drawer reading the deliveries db, with one outcome per notifier.
- A "Resend" action per delivery, with a confirmation when the delivery already succeeded.
- Account identifiers masked by default.
- **The trades store is built for a later move to Postgres**: behind an owner-bound store class like `OwnedNotifiers` and `OwnedDeliveries`, with SQL in a portable form where one exists. It is the only table that grows without bound, so it is the one most likely to outgrow SQLite (see "Database: SQLite, its limits, and a move to Postgres" under "Decisions").

### Phase 4 — Alerts history

- Persist what `send_alert` emits, including alerts suppressed by the cooldown or an email limit.
- Write the support log here too (see "Support log and support access" under "Tenancy design").
- List grouped by alert key, with a detail drawer and deep links from alert emails.
- A place for what a user should know about their own notifiers, such as code that read a `raw` value the trade does not have. Asked for by the project owner on 2026-12-28; not designed.
- Show whether alert email is configured at all, so "no alerts" cannot be mistaken for "alerting works".

### Phase 5 — Relays

- Read-only status first: poller and listener health per relay.
- The numbers of the sheet queue next to it: trades waiting, how late the oldest is, and the size, duration and outcome of recent runs (see "The queue of trades to write"). A user sees their own; the admin sees the totals of the deployment.
- Then add / edit / delete. Relay settings are read through env getters and the engines start once at boot, so each relay must first be startable and stoppable on its own. A change is applied by stopping and starting that relay only: a restart of the process, planned at first ("Save and restart"), would let any user interrupt everyone's listeners.
- Broker credentials move into the store here, encrypted (see "Secrets at rest" under "Tenancy design").
- Relays get their own id, owner and label, and pollers their own id (see "Ownership of data" under "Tenancy design").
- **The database clean-up that was left for this phase**, because it reworks the same code (see "Database: SQLite, its limits, and a move to Postgres" under "Decisions"):
  - The SQL of the watermarks and the bridge cursor moves out of `poller_engine.py` into a module of its own.
  - No code outside the database packages holds a SQLite connection or catches a SQLite error: callers get a store and catch a store error. Eight files did on 2026-12-26; the database section lists them.
  - The three small fixes: a range instead of the prefix `LIKE` in the dedup query that reads a relay's rows, write-ahead mode and a busy timeout on the metadata file, and pruning dedup rows daily instead of only at startup.
- First-time import follows the notifier rule: relays are imported from env once, owned by the admin and with their name as id, after which the store wins over `RELAYS` and the broker env vars.
- The local stack needs a new off switch in the same change (`FAKE_FILL_RELAYS`, added in phase 2, already loads a relay with no poller and no listener and may be the model for it). Today `RELAYS=` in the `.env.local` template is what keeps a fresh local stack from polling real broker accounts; once the store wins over env, that line stops working. The switch must keep stored relays from starting (no polling, no listener) while the API and console still run, and the template (`env_examples/env.local`) must set it.

## Open questions

- **Google Sheet: how its notifier plugs into the core.** Its code belongs in `services/integrations/google/`, but the core lists every type of notifier itself (`notifier/records.py` and the unions of `console/models.py`). To decide at the start of pull request 6.
- **Google Sheet: "0 days" does not mean that nothing is stored.** The setting covers the queue. The latest trade of each source has its own setting on the relay (built, `keepsLatestTrade`), and the fill audit log keeps 30 days of trades, readable (see "The fill audit log is readable"). Until the audit log is settled, the form must say what the setting covers.
- **Google Sheet: dates.** A cell is text, a number, a boolean or empty, so a timestamp is written as text. Real date cells, and in which time zone, were not decided.
- **Google Sheet: a tab the user turned into a table.** A row appended by tab id lands below the last row that holds anything, and the table does not grow around it (tested on 2026-12-28). The user's rows then sit under the table, not in it. Whether the form should say so is for pull request 7.
- **A hard stop for webhooks, and their short retries.** The queue and the pause are for the Google Sheet notifier only. A webhook that is the only notifier of a relay is sent the same trades by the poller with no end, and by the listener for about 21 minutes, after which its trades are dropped unless the relay also has a poller.
- **One user's slow code or slow receiver delays others.** One run at a time in the user code sandbox, so each user with slow code can make the others wait up to 10 seconds per turn. The trade queue gives each user one part at a time and takes users in turn (built in pull request 5). Webhook retries of all users are still sent one by one, and previews do not take the turn that delivery runs take: both before registration.
- **Google Sheet duplicate row after a lost response.** A write that reached Google but whose response was lost is retried and written twice. The notifier does not deduplicate (decided). The trade queue limits it: after three sends in a row without an answer the part is given up, so a part is written three times at most.
- **Update SQLite in the image** (its own pull request, after pull request 5 of the Google Sheet notifier; decided on 2026-12-28). SQLite documents a rare bug that can corrupt a database in write-ahead mode when two connections write or checkpoint at the same instant. It is fixed in 3.51.3, 3.50.7 and 3.44.6. The image has Debian's 3.46.1, whose patches do not include the fix. Every database file is concerned, and the queue adds writing threads.
- **Google Sheet: a direct send of more than 25 trades** (pull request 6). With 0 days and the sheet as the only notifier, a send that stops halfway is sent again whole by the engine, and the first rows appear twice; with no answer, the poller repeats it without end. The delivery row has a count of direct sends without an answer (`unanswered_send_count`) for this: pull request 6 stops at three.
- **The listener gives up after about 21 minutes, also when the queue cannot be written.** `TradesNotQueuedError` is retried like any failure that can pass, three times; then the fills are dropped, unmarked. With a poller they are sent again; without one they are lost. The same holds today for `RetryNotQueuedError`.
- **Three kills before a request leaves give up a part that was never written.** A kill after "about to send" cannot be told from a send without an answer. "About to send" is committed as late as the queue can; the notifier of pull request 6 must do everything that can wait (the token, the limit on writes) in `prepare_part`.
- **A re-send that picked up other fills can reach a notifier twice.** A notifier that already has a delivery is skipped only when the re-sent payload has the same `deliveryId`. After a crash or a failed mark, the listener or the poller can rebuild the payload with more fills; that is a new delivery, and the notifier that already has the earlier trades is sent them again. A webhook receiver deduplicating on `deliveryId` does not catch it either (the README's "known gap"). For the Google Sheet notifier this is a duplicate row. Closing it needs a record per fill or per trade, not per payload. The sheet queue has that record (see "How the queue is built"); webhooks do not.
- **`failed` rows left behind by a re-send.** When every notifier fails and the next attempt carries other fills, the first delivery's rows stay `failed` (`is_resent_by_engine` set) although their trades were delivered. They are not counted as lost, but phase 3 must show them as failed attempts, not as lost trades.
- **Fills the listener drops are not counted as lost deliveries.** When every notifier fails and the listener runs out of retries, it drops the fills and emails, as before. The deliveries db row stays `failed` with `is_resent_by_engine` set, so the console shows "Failing" but does not count the loss. The poller may still deliver those fills later.
- **No way to resend from the console yet.** A delivery that ended as `failed` (a 4xx, or the retries ran out) can only be recovered outside the console until phase 3 adds "Resend". The payload is no longer stored at that point, so phase 3 has to decide where trade content is kept and for how long. **To discuss:** a hand test on 2026-12-23 hit this directly (the retries ran out seconds before the notifier was fixed, and nothing in the console could send the payload again). Points to settle: whether "Resend" should come before phase 3; whether a `failed` row keeps its payload, and for how long (today trade content is at rest only while a row is `retrying`); whether a resend reuses the same `deliveryId`; and whether fixing a notifier should offer to resend what it missed.
- **"No deliveries yet" can be untrue.** Delivery records are pruned after `DELIVERY_RETENTION_DAYS` (30 by default), and the summary is built from the rows that remain. A notifier whose last delivery is older than that shows "No deliveries yet / Nothing has been sent to it yet", as if it had never been used. Found by reading `prune()` and `count_deliveries_by_notifier()` during the wording review of 2026-12-23; not reproduced. Options: word it for what is known ("No deliveries on record"), or keep a last-delivery time per notifier that pruning does not remove.
- **The "delivery failed, no more retries" alert is throttled per notifier.** Several lost deliveries within `ALERT_COOLDOWN_MINUTES` produce one email; the others are only in the logs and the deliveries db.
- **A retry in flight when the relay stops is sent again.** The row is still `retrying` after a restart. If the first send had reached the receiver, it gets the payload twice (same `deliveryId`). Same class as the lost-response case below.
- **Deliveries db down during a partial failure.** If the retry cannot be stored, the fills stay unmarked and the engine re-sends them, so the notifier that succeeded gets the payload again on every attempt while the deliveries db stays unreadable. Chosen over losing the failed notifier's delivery.
- **Shared-mode routing on a real host.** `/console/api/*` winning over `/console/*` was confirmed with a real Caddy and the repo's own Caddyfile (the adapted config orders the API route first). It has not been run inside another project's Caddy, where the snippet is imported next to that project's routes. Check on the first shared deploy.
- **No Caddy or browser in CI.** The routing and the browser run above were done by hand. The E2E stack still has no Caddy and no console container.
- **Flag turned off.** The `console` container keeps serving the static UI until it is removed by hand (see "Build and deploy"). The CLI could remove it; not done.
- **The fill audit log is readable.** `fills_audit.jsonl` on the `relay-logs` volume holds 30 days of fills and payloads: trades, prices, order and execution ids. The encryption pull request left it alone, with the console on as well as off. "Tenancy design" limits it to env relays once other users have relays. Open: whether it should also be encrypted, or off by default with the console on.
- **Session expiry under an open form.** A `401` on save sends the operator to the login and the unsaved form is lost. Acceptable with a 24-hour session; revisit if forms grow.
- **Test payload type.** A test delivery reuses the trades payload with no trades and a marker in `errors`. A dedicated `type: "test"` payload would be cleaner, but it changes the public webhook contract that receivers parse. Not decided.
- **Login throttle is in memory.** A relay restart clears it. Kept in memory by the tenancy design, with two more limits.
- **httpx logs full request URLs with the console off.** The `httpx` logger writes each request's URL at INFO, so a webhook URL that embeds a token reaches the container logs. With the console on it no longer does, since the encryption pull request. With the flag off nothing was changed, on purpose.
- **How two-factor sign-in is built** (before registration). Required for the admin, offered to users (decided). It protects against a password that leaked without the machine being compromised: `.env` is also on the machine that deploys, and the password is typed into a browser. It does nothing against someone who already has the droplet. Proposed on 2026-12-25, to confirm when it is built: an authenticator app; the second factor is set up in the console at the first sign-in and stored in the database, not in env; a command on the droplet resets it, so access to the droplet remains the way back in. Still open: a user's password reset by email, which must not bypass it.
- **The console's host name** (before registration). Decided; not designed: the setting, DNS, the Caddy snippet, shared mode, and the move for an existing deployment. Not needed before the registration step: its pull request proposes the design, and the project owner reviews it there.
- **Backups** (before registration). Not designed; see "Before registration opens". To be put in place at the end, as the last step before registration opens (project owner, 2026-12-25).
- **Changing an email address** (before registration). Not designed.
- **Privacy notice and terms** (before registration). Needed before storing other people's trading data. Not written, and what the law requires has not been checked.
- **Where a new relay starts** (phase 5). A new relay has no watermark or dedup rows, so its first poll sends every trade the broker still reports. The same happens when a relay is deleted and added again. A payload that then holds the same trades as the first time carries the same `deliveryId`, so a receiver that deduplicates on it drops it; a payload that groups the trades differently has a new one and is not dropped.
- **One alert when a broker fails for many users.** Today's design emails each user, which can use up the shared limit of 30. A single "IBKR is failing for N users" alert to the admin was suggested, not decided.
- **Dedup rows are pruned only when the relay starts.** A relay that runs for months keeps them longer than `DEDUP_RETENTION_DAYS`. Make it daily, in a separate change; planned with phase 5, with the two other small database fixes (see "Database: SQLite, its limits, and a move to Postgres").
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
- **Docs** — README (new env vars, Makefile targets, endpoints), `ARCHITECTURE.md`, a new `services/console_ui/CLAUDE.md` with its Copilot mirror, and the updated `cli/CLAUDE.md` with its mirror.
- **CI** — add the UI lint, typecheck, test and build steps.
