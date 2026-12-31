---
applyTo: "services/console_ui/**"
---

# `services/console_ui/` — Web console UI

React single-page app (TypeScript, Mantine, TanStack Query, React Router, Vite) served under `/console/`. It is a client of the console API in `services/relay_core/console/` — see `relay_core.instructions.md` for the backend rules. Plan, UX guidelines and phases: `docs/console-plan.md`.

## Commands

Run from the repo root. Each installs the npm dependencies first when `package-lock.json` changed.

| Command                                         | Does                                                                                                                                                        |
| ----------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `make dev`                                      | Whole dev session: local stack (console turned on by `.env.local`), backend restart on source change, and this dev server. Ctrl-C stops it                  |
| `make console-dev [API=http://localhost:15011]` | Dev server alone, with hot reload on `http://localhost:5173/console/`, proxying `/console/api` to `API` (default `http://localhost:15001`, the local stack) |
| `make console-test`                             | Vitest — also part of `make test`                                                                                                                           |
| `make console-typecheck`                        | `tsc` on the app and on `vite.config.ts` — also part of `make typecheck`                                                                                    |
| `make console-lint`                             | Prettier (rewrites files), then ESLint with zero warnings allowed — also part of `make lint`                                                                |
| `make console-build`                            | Typecheck, then build `dist/`                                                                                                                               |

**Run `make lint`, `make typecheck` and `make test` after every change here**, as for the Python code. After changing `Dockerfile`, `Caddyfile` or the Caddy snippet, also check the built image by hand (see "Image" below): the E2E stack does not run this container.

## Layout

```
src/
  routes.tsx  every address of the console, for React Router's data mode · App.tsx · main.tsx
  api/        client.ts (fetch wrapper, ApiError) · types.ts (generated contract)
              queries/  TanStack Query hooks, one file per feature: queryClient.ts · session.ts · notifiers.ts · relays.ts · googleAccounts.ts · sandboxCode.ts
  auth/       LoginPage · SignInForm · RequireSession · SessionEndedCover · keptForm.ts (a form that waits behind the sign-in)
  shell/      DashboardPage (header, banners)
  components/ shared UI used by more than one feature, grouped by kind: form/ (SecretField, FormSectionTitle) · status/ (Freshness)
              unsavedChanges/ (DiscardChangesModal, useLeaveBlocker.ts) · useIsPhone.ts
              useFocusReturnOnUnmount.ts: for a dialog that is mounted open
              codeEditor/  code against `$context`, for any notifier: CodeField (what a form uses) · CodeEditor (CodeMirror, a file of its own in the bundle)
                           PlainCodeBox (stands in for it) · codeBox.ts (what both offer) · codeSize.ts · untrustedText.ts
                           contextFields.ts (what `$context` holds) · contextPaths.ts · contextReferences.ts · contextCompletion.ts   ← pure logic, no React
  notifiers/  NotifiersSection · NotifierList · NotifierDrawer · NotifierTypePicker · NotifierForm · ConfirmModals · DeliveryStatusCell
              form.ts · newNotifierRoutes.ts · relaysWithoutNotifier.ts · consequences.ts · deliveryStatus.ts · format.ts   ← pure logic, no React
              webhook/  what only a webhook has: WebhookForm · WebhookFields · webhookValues.ts (pure logic)
              googleSheet/  GoogleSheetForm · LastProblem · SheetFields (account, file, sheet) · FileSelect · SheetSelect · ColumnsFields (code, fields, preview) · TradeFields
                            KeptTradesSwitches · PreviewResults · KeepUnsentDaysField
                            googleSheetValues.ts · fileOptions.ts · seenTrades.ts · waitingTrades.ts (texts)   ← pure logic, no React
  googleAccounts/  GoogleAccountsSection · DisconnectAccountModal · RepairButtons · RepairOutcome
              signIn/  googleReturn.ts (Google's answer in the address) · captureGoogleReturn.ts · returnVisit.ts · GoogleReturnPage
                       useGoogleSignIn.ts (the window) · GoogleSignInProgress · signInChannel.ts (between the two pages)
  test/       setup.ts · fakeApi.ts · fakeGoogle.ts (Google's window and its answer) · codeBox.ts (the editor) · browserKeys.ts · render.tsx
```

## Rules

- **A component that is not specific to one feature lives in `src/components/<kind>/`** (`form/`, `status/`, `codeEditor/` and `unsavedChanges/` today; add `layout/`, `feedback/`, … when a first component needs one — no empty folders). It must not import from a feature folder (`notifiers/`, `auth/`, …): types it needs either come from `api/types.ts` or are defined and exported by the component itself, as `SecretMode` is by `SecretField`. A component used by a single feature stays in that feature's folder until a second feature needs it.
- **Query hooks live in `src/api/queries/`, one file per feature, with no barrel `index.ts`.** A new feature (trades, alerts, …) adds its own file there with its query key and hooks; components import from the feature file (`../api/queries/notifiers`), so an import says which data it depends on. Hooks do not go next to the components: features read each other's data, and one folder keeps the API surface reviewable. Signing out clears every cached query except the session, so a new feature needs no change in `session.ts`.
- **Prettier formats everything here** with the settings in `.prettierrc.json`: `printWidth: 100`, `tabWidth: 2`, `useTabs: false`, and Prettier's defaults for the rest. The file also stops editor-level settings from applying. `make lint` runs `prettier --write` before ESLint, so it rewrites files — run it before committing. CI runs lint and tests and then fails on any `git diff`, which is what catches code committed unformatted. Do not hand-align or re-wrap code against it; `dist/`, `node_modules/` and `package-lock.json` are excluded in `.prettierignore`. The version is pinned exactly in `package.json`, because a new Prettier release can reformat existing files: bump it in its own commit together with the reformatting.
- **API types come from the generated contract, never by hand.** Import them from `src/api/types.ts`, which re-exports the `ConsoleApi` namespace generated by `make types` from `services/relay_core/console/models.py`. A backend change the UI does not follow must fail `make typecheck` — a hand-written copy of a shape defeats that. `@relayport/types` is a `tsconfig` path to `.d.ts` files only: always `import type` (ESLint enforces it); a value import would not resolve at build time.
- **Closed sets get a `Record` over the generated union** (`BROKER_LABELS: Record<RelayName, string>`, `TYPE_LABELS`). Adding a broker or a notifier type in the backend then fails the typecheck until the UI handles it. Never fall back to a default label.
- **A relay is identified by its `id`, never by its broker or its label.** `GET /relays` returns `id`, `broker` and `name`, and a notifier's `relays` lists ids (`RelayId`). Several relays can share a broker, so compare and look up by `id` only. To show a relay, use `relayLabel(relay)` (its name, or its broker's label for a relay defined in env, whose name is its id); for an id out of a notifier's scope use `relayLabelOfId(id, relays)`, which also covers a relay that no longer runs. Pass `RelaySummary` objects between components, not bare ids, so the label is always at hand.
- **Every API call goes through `apiRequest`.** It sends the CSRF header (`X-RelayPort-Console`) on state-changing requests and turns every failure into an `ApiError` (`status` 0 = no response). Never call `fetch` directly. `API_BASE` and `CSRF_HEADER` in `client.ts` must match `CONSOLE_API_PREFIX` in `relay_core/console/api.py` and `CSRF_HEADER` in `relay_core/console/auth/middleware.py`.
- **One form for every type of notifier, one folder per type.** `NotifierForm` holds what all types share: name, on or off, relays, test, save, delete, server errors. `form.ts` has the logic of those fields. A type's folder (`webhook/`) brings its texts, its fields, its validation, its payloads and its map of server field errors, and renders `NotifierForm` with them. `NotifierForm` hands it the parts of the test delivery, and the type decides where they go. Nothing in the shared files names a field of one type. Every patch sends the stored `type`, also the on/off switch in the list; `isEmptyPatch` ignores it.
- **Secrets are write-only — in the UI too.** The API never returns one, so there is nothing to pre-fill. A stored secret is shown through `SecretField` as "Set · ends in …" with explicit Replace / Remove. Never render a masked, pre-filled input: a blank could then mean "keep" or "erase". On save, an untouched secret must be **absent** from the patch (`toWebhookPatchPayload`), a replaced one a string, a removed one `null`.
- **Secret inputs opt out of autofill** (`autoComplete="off"`, `data-1p-ignore`, `data-lpignore`), so a password manager does not drop the console password into a webhook secret.
- **"Add notifier" asks for the type first**, with an address for each form (`newNotifierRoutes.ts`), unless the API offers one type only. A type without a branch in `NotifierDrawer` or `destinationLabel` fails the typecheck. So does one that does not say, in the records of `NotifierDrawer`, whether its form holds code (`HOLDS_CODE`) and what is shown when it is not offered.
- **A user's code reads one object, `$context`.** `contextFields.ts` describes each of its fields, checked against the generated type: a change in `relay_core/user_code_sandbox/context.py` fails the typecheck until it is described. "Insert" always writes the full path from `$context`, whatever names the code declares.
- **The console reads the user's code, and never runs it.** `contextReferences.ts` works on the syntax tree, for the suggestions and to underline a name that `$context` does not have. Nothing in `raw` is underlined: only the broker knows what is there.
- **A form with code uses `CodeField`** (`components/codeEditor/`), whatever the code returns: the cells of a row, or the document of another notifier. It knows `$context` and nothing of a destination. What the code must return, its starting example, its preview and its checks belong to the type of notifier.
- **The code editor is loaded with the first form that shows it** (`lazy` in `CodeField`). When it cannot be loaded, `PlainCodeBox` takes its place, so everything a form does with the code goes through `codeBox.ts`. Nothing outside `CodeEditor` and the pure logic next to it may import CodeMirror. Tab leaves the editor: do not bind it.
- **A form that holds code outlives its session** (`useKeepFormBehindSignIn`). `RequireSession` hides it with React's `Activity` and shows the sign-in over it: the same user goes on, and for anyone else the form and all cached data are dropped. It is in memory only: never in browser storage. A hidden form has no effects, so an effect must be able to stop and start again. This is also why no query is ever dropped for being unused (`gcTime` in `queryClient.ts`).
- **The router takes one blocker at a time** (`useLeaveBlocker`), which only works in React Router's data mode. The sheet form asks before Back, a link or a reload drops its changes; the webhook form asks on Cancel only. Call `allowLeaving()` before a navigation of the form's own.
- **The access to a Google file is the server's to judge.** The form shows its answers. The names of the file and the sheet are the server's too: when the sheets it read show another name than the form has, the relay has stored it, and `SheetFields` has the list of notifiers read again. The form's own values are left alone. It asks for the sheets once per file and keeps them for a minute, since Google's checks are limited to 5 per minute and a save uses one.
- **The form says once what is wrong with a sheet notifier.** `LastProblem` is what last kept its trades from being written, with "Try again now". `SheetFields` leaves it out while it finds itself that the account or the file cannot be used, and until the file is checked: the fields then say what is wrong now, and a try would fail the same way. After a try, what is shown comes from the answer (`findTryOutcome`): the problem goes when the trades were written.
- **The current file is always in the list of files** (`buildFileOptions`), also when Google leaves it out or its account is disconnected: a saved choice must never look empty. A file is named by its account and its id, because two accounts can hold the same one.
- **The list never shows a full destination URL** — host only (`destinationHost`). Webhook paths and queries carry tokens. The full URL belongs in the edit drawer.
- **Never claim a state the console cannot back up.** No green "healthy" mark without delivery data; a test result is hidden once the form values the test uses change (`toTestedValues`; all of them by default). Those are also the only ones checked before a test; while the data is stale (two failed fetches) the dashboard says so and dims the list.
- **The "Last delivery" column comes from `deliveryStatus.ts`** (`findDeliveryStatus`), which reads the list response's `deliverySummaries`. `null` there means the delivery records could not be read and is shown as "Unknown", never as "No deliveries yet". A paused notifier reads "Paused" whatever its records say. Then comes the account of a Google Sheet notifier: "Not connected" when its `connectionId` is not among the user's accounts, "Access ended" when that account's `endedAt` is set, whatever was delivered before. The accounts are passed in as `null` while they are not known or could not be read, and nothing is claimed about them then. The icon and colour come from a `Record` over the status kinds in `DeliveryStatusCell`; the word next to the icon carries the state.
- **State the consequence before delivery stops.** Pausing or deleting a notifier that leaves a relay with no enabled notifier must go through `useNotifierActions` (confirmation) and `relaysWithoutNotifier.ts` (`relaysLeftWithoutNotifier`). The texts are in `consequences.ts`, by type: a webhook's trades are marked processed and **not sent later**; for a Google Sheet, trades that already wait stay while it is paused and are deleted with it. A pause of a sheet asks first while trades wait, or while their number is not known.
- **`captureGoogleReturn` is the first import of `main.tsx`, and stays there.** It takes Google's code out of the address before any other module runs, and a module, unlike an effect, runs once per load also under StrictMode: the relay refuses a code sent twice. `main.test.tsx` loads the real `main.tsx`. Never put the code or the `state` in React state, a message, a log or browser storage.
- **Google's window opens in the click itself**, empty, before the relay is asked for the address (`useGoogleSignIn`): opened later, the browser blocks it. Its `opener` is removed.
- **Never read `popup.closed` to learn that the user gave up.** Google's file window sends an opener policy that makes it read `true` while the window is open, and the page can no longer close it (tested in Chromium and Chrome). The page says "If you closed it, start again", and gives up after ten minutes.
- **The two pages speak through a `BroadcastChannel`** (`signInChannel.ts`), by the public `attemptId`. Every message is parsed, and one about another attempt is ignored. The return page closes itself only when the page that asked has answered; otherwise it says what to do.
- **A page can be told that a sign-in failed although the account is connected**, so the accounts are read again after every end.
- **Text from Google, a broker or a user is shown as text only**: file names, sheet names, account addresses, trades, cells, code, errors. A name or a value of a trade goes through `untrustedText.ts`, which cuts it and makes invisible characters visible.
- **Forms and details are drawers with their own route** (`/notifiers/new`, `/notifiers/:id`), rendered through the dashboard's `<Outlet />`. A drawer or a dialog gets the name of its close button from `theme.ts`. Modals are for confirmations only. No toasts for errors: a field error goes on its field (`mapServerErrors`), anything else in an alert at the top of the form.
- **Escape closes one layer.** Mantine hears the key on `window`, for every open dialog, and React can render between two of its listeners. So a dialog over the drawer is mounted only while it is open, the drawer ignores Escape meanwhile (`closeOnEscape`), and the code editor marks itself while its suggestions are open (`data-mantine-stop-propagation`). jsdom does not show a mistake here: use `renderBetweenKeyListeners()` (`test/browserKeys.ts`) in the test, and try it in a real browser.
- **Server validation is the authority.** The form's own validation (`validateSharedValues`, `validateWebhookValues`) only saves a round trip. Map every server field error onto the form; an error that matches no field must still be shown (`unmapped`).
- **Never refetch under an open form.** `useNotifiers({ paused })` stops the interval and the focus refetch while a drawer route is open.
- **The sign-in page asks for a user name and a password.** It sends the name trimmed (`signInName`) and the password exactly as typed. The API answers a wrong name and a wrong password alike, so the page says "Wrong user name or password." and must never suggest which one it was.
- **A `401` ends the session.** `createQueryClient` sets the session to `null` on any 401; `RequireSession` then shows the login. Do not add per-call 401 handling. The return page is the exception: what it does runs outside React and outside `RequireSession`, so it reads the 401 itself.
- **The base path is `/console` in three places** — `BASE_PATH` in `vite.config.ts`, `BASENAME` in `src/main.tsx`, and the Caddy route. Change them together.
- **`/console` without the trailing slash must load too**: the app navigates there (closing a drawer), so a refresh requests it. The public Caddy redirects it to `/console/`; the dev server does the same through the `redirectBasePathWithoutSlash` plugin in `vite.config.ts`, because Vite alone answers the bare path with an error page.
- **No third-party origins.** The container's `Caddyfile` sends a Content-Security-Policy that allows only the page's own origin. No CDN fonts, scripts, images or analytics; no inline `<script>` (which is why Mantine's `ColorSchemeScript` is not used).
- **Dependencies:** runtime deps are exact pins, dev deps a major range — the repo's rule. `package-lock.json` is committed. `.npmrc` sets `ignore-scripts=true`: do not add a dependency that needs an install script without a reason written next to it.
- **Build-time env:** the CLI builds the bundle in an environment stripped of everything in `.env`. Never read a secret at build time, and remember Vite embeds any `VITE_*` variable in the public bundle.

## Tests

- **Flow tests render the whole app** (`renderConsole(path)`) against `installFakeApi()`, an in-memory console API over `fetch`. It enforces what the UI relies on: session required, CSRF header, write-only secrets, patch semantics. Assert on what was sent with `api.callsTo("PATCH /notifiers/n1")`; inject a failure with `api.respondOnce(...)` or `api.offline = true`.
- **When the backend contract changes, update `fakeApi.ts` with it.** It is typed with the generated types, so a shape change fails the typecheck, but a behaviour change (a new rule in a handler) does not.
- **Pure logic is tested without React** (`webhook/webhookValues.test.ts`, `relaysWithoutNotifier.test.ts`, `deliveryStatus.test.ts`, `client.test.ts`).
- **The code editor in a test:** `writeCode()` and `readCode()` (`test/codeBox.ts`). jsdom has no layout, so typing in it is only tried in a real browser.
- Query by role and accessible name, as an operator would find the control. `App` takes `env="test"`, which turns off Mantine's transitions and portals.
- No real timers or sleeps: use `findBy…` / `waitFor`.

## Image

- `Dockerfile` is `caddy:2-alpine` plus the pre-built `dist/` — **no Node stage, on purpose**: the droplet must never install `node_modules`. A missing `dist/` fails the image build; `make console-build` produces it locally, and the CLI builds and ships it on deploy (see `cli.instructions.md`).
- `Caddyfile` (inside the container) serves `/console/*`: hashed files under `/assets/` are cached forever and a missing one is a 404; every other path falls back to `index.html` with `no-cache`, so a deep link loads the app. Its global `log` block leaves the query and the referrer out of the log, as in `infra/caddy/Caddyfile`: keep the two the same.
- The service sits behind the `console` Compose profile, so it is neither built nor started unless `WEB_CONSOLE_ENABLED` is on.
- To check the image by hand: `make console-build`, `docker build -f services/console_ui/Dockerfile -t console-check .`, run it with `-p 18089:80`, then `curl -i http://localhost:18089/console/` and a deep link.
