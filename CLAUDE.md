# RelayPort — Project Guidelines

RelayPort is a **relay between broker accounts**: a common interface that bridges multiple brokers (currently IBKR and Kraken) to outbound notification layers (currently webhooks). Current flow: Broker → User (trade fill events). Future: User → Broker (order placement).

This file holds **cross-cutting rules** that apply everywhere. Per-directory rules live in nested `CLAUDE.md` files (loaded on demand when Claude touches files in that subtree). Architectural prose lives in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Where to find more guidance

| When you are working in…      | Read…                                                                                                                                              |
| ----------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cli/`                        | [cli/CLAUDE.md](cli/CLAUDE.md) — deploy modes, env files, rsync invariant, Makefile rules                                                          |
| `services/` (anywhere)        | [services/CLAUDE.md](services/CLAUDE.md) — test conventions, three-model layout                                                                    |
| `services/relay_core/`        | [services/relay_core/CLAUDE.md](services/relay_core/CLAUDE.md) — registry, engines, notifier, dedup, auth                                          |
| `services/relays/`            | [services/relays/CLAUDE.md](services/relays/CLAUDE.md) — fee + timestamp normalisation                                                             |
| `services/relays/ibkr/`       | [services/relays/ibkr/CLAUDE.md](services/relays/ibkr/CLAUDE.md)                                                                                   |
| `services/relays/kraken/`     | [services/relays/kraken/CLAUDE.md](services/relays/kraken/CLAUDE.md)                                                                               |
| `services/integrations/`      | [services/integrations/CLAUDE.md](services/integrations/CLAUDE.md) — external services that are not brokers (Google accounts)                      |
| `services/market_data/`       | [services/market_data/CLAUDE.md](services/market_data/CLAUDE.md) — Yahoo client, error hierarchy                                                   |
| `services/debug/`             | [services/debug/CLAUDE.md](services/debug/CLAUDE.md)                                                                                               |
| `services/console_ui/`        | [services/console_ui/CLAUDE.md](services/console_ui/CLAUDE.md) — web console UI (React): generated API types, write-only secrets, tests, image     |
| `services/user_code_sandbox/` | [services/user_code_sandbox/CLAUDE.md](services/user_code_sandbox/CLAUDE.md) — runs users' code (hostile): engine, limits, container, attack tests |
| `services/shared/`            | [services/shared/CLAUDE.md](services/shared/CLAUDE.md)                                                                                             |
| `infra/`                      | [infra/CLAUDE.md](infra/CLAUDE.md) — Caddy snippets, `route_prefixes`                                                                              |
| `types/`                      | [types/CLAUDE.md](types/CLAUDE.md) — TS + Python types regeneration                                                                                |

**Playbooks** (rare procedures) live as skills in [.claude/skills/](.claude/skills/):

- `add-relay-adapter` — full 11-step procedure for adding a new broker
- `refresh-flex-fixtures` — sanitize and commit Flex XML fixtures
- `add-caddy-route` — add a new routed service (snippet + `route_prefixes` + token + alias)
- `export-new-model-to-types` — register a model in `SCHEMA_MODELS` and regenerate

## Code Quality (MANDATORY)

- **Always apply best practices by default.** Use idiomatic Python naming, file organization, and patterns. When a clearly better approach exists (naming, structure, error handling), use it directly and explain why — don't ask permission.
- **NEVER use deprecated APIs.** Examples: `asyncio.get_event_loop()` → `asyncio.get_running_loop()`; `datetime.utcnow()` → `datetime.now(UTC)`; Pydantic v1 `parse_obj` / `dict()` → v2 `model_validate` / `model_dump`. Scan docs for "deprecated" before relying on anything new. A deprecation warning in CR is a regression — fix the call, don't suppress.
- **No unused imports.** After any edit, verify every `import` is used. Remove what isn't.
- **No `__all__`.** All imports are explicit (`from module import X`); star-imports are never used.
- **No `assert` for runtime guards.** `assert` is stripped under `python -O`. Use `if … raise RuntimeError(...)` (or `die()`) for invariants that must hold at runtime.
- **Run `make lint` after every code change.** Ruff enforces unused imports (F401), import ordering (I001), unused variables, bugbear pitfalls, and modern idioms. `make lint FIX=1` auto-fixes safe issues. It also formats, with Prettier, the web console (`services/console_ui/`), the user code sandbox (`services/user_code_sandbox/`) and **every Markdown file** of the repo (`make markdown-format`) — it rewrites those files — and CI fails if lint or tests leave any `git diff`. So run it after editing a `.md` file too: a table you aligned by hand, or did not align, is rewritten.
- **Centralise env var reads into typed getter functions.** Each env var is read in exactly one place — a getter in the module that owns it (e.g. `_get_flex_token()` in `relays/ibkr/__init__.py`). Getters apply `.strip()` and type conversion. Never call `os.environ.get()` inline outside a getter.
- **Getters must validate and fail fast.** Every getter must validate and `raise SystemExit("<descriptive message>")` on bad input — never propagate silently. Wrap `int()` / `float()` in `try/except ValueError`. Check emptiness on required strings. Callers should never have to validate a getter's return value.
- **Prefer pure functions over side-effect functions.** Never write `apply_*()` / `set_*()` that silently mutates `os.environ`, globals, or module-level caches. Compute and return; let the caller decide. If a side-effect is truly unavoidable, add an inline comment at every call site: `# Mutates X to enable Y`.
- **Never bulk-set `os.environ` with empty-string fallbacks.** `os.environ[key] = env(name, "")` silently overrides downstream defaults (e.g. Terraform `variable` defaults, library config) with empty strings, breaking `tonumber()`, validation blocks, and non-string parsing. Only export when source value is present and non-empty; `os.environ.pop(key, None)` otherwise.
- **Verify Markdown table integrity after every edit.** Insert/rewrite a `|`-delimited row → count column dividers on the changed row AND the header/separator rows. All must match. Two known failure modes: (1) a bare `|` inside a cell (`HH:MM AM|PM`) splits the row — escape as `\|` or rewrite (`HH:MM AM/PM`); (2) an extra `| ----- |` segment in a separator row. Sanity check: `awk -F'\|' 'NR>=START && NR<=END { print NR": "NF" cells" }' README.md` — every row must report the same `NF`.
- **Update README.md when changing public interfaces.** CLI commands, Makefile targets, API endpoints, env vars — reflect the change.
- **Update CONTRIBUTING.md when the project's shape changes.** It is how an outside developer learns how RelayPort is built. A new, renamed or removed service, package or make target, or a change in how the parts work together, updates its architecture section, diagrams, command list and structure in the same change.
- **Update the `add-relay-adapter` skill when what an adapter needs changes.** It is the checklist for the next broker, and nothing fails when it is out of date. In the same change, update `.claude/skills/add-relay-adapter/SKILL.md` whenever you add something to one adapter that every adapter needs (a file, a test, a function), change the contract (`BrokerRelay`, `PollerConfig`, `ListenerConfig`, `Fill`, `Trade`), or add a table or list with one entry per broker, wherever it is. Something added to both `ibkr/` and `kraken/` is the usual sign.

## Security Rules (MANDATORY)

- **No hardcoded credentials.** Passwords, API tokens, secrets, keys must come from env vars (`.env`, `TF_VAR_*`). Never write real values in source files.
- **No hardcoded IPs.** Use `DROPLET_IP` from `.env.droplet`. In docs use `1.2.3.4` as placeholder.
- **No hardcoded domains.** Use `example.com` variants in docs and code (`trade.example.com`); actual domain loaded at runtime via `SITE_DOMAIN`.
- **No email addresses or personal info.** Never write real names, emails, or account IDs in committed files. Use `UXXXXXXX` for IBKR account examples.
- **No developer-machine paths.** Never write absolute paths like `/Users/john/…` or `C:\Users\john\…` in committed files. Reference sibling projects by name only.
- **A log line holds a request's path only through `describe_request_path()`** (`relay_core/request_path.py`; market data has its own in `routes/middlewares.py`): as it was sent and cut. Whoever sends a request chooses its path, with or without a session: decoded, it can hold a line break and write a log line of its own, and uncut it makes a log line as long as they like. Never log `request.path`.
- **No logging of secrets or sensitive operational data.** Never `log.info()` tokens, passwords, API keys, account IDs, account aliases, IPs, domains, or email addresses (mask them — see `alerter._mask_email`). Log actions and outcomes, not credential values. Never log full model dumps at `info` — use `log.debug` with field exclusion: `log.debug("Trade: %s", trade.model_dump_json(exclude={"accountId", "acctAlias"}))`. Prefer counts, symbols, statuses over full objects.
- **`.env`, `.env.droplet`, `.env.relays`, `.env.local`, `*.tfvars`, `.env.test` are gitignored.** Never commit them. Use `env_examples/` templates with placeholder values. The encryption key directories (`.secrets/`, `.secrets.local/`, `.secrets.test/`) are gitignored too: never read a key file into a log, an error or a test fixture.
- **Raw Flex XML dumps must never be committed.** Live Flex responses contain real account IDs, execution IDs, and order IDs. Always sanitize via `make ibkr-flex-refresh` (or `services/relays/ibkr/fixtures/sanitize.py`). Intermediate raw file `services/relays/ibkr/fixtures/raw.xml` is gitignored. Only sanitized fixtures (`activity_flex_sample.xml`, `trade_confirm_sample.xml`) are committed.
- **Terraform state is gitignored** — `terraform.tfstate` contains SSH keys and IPs.
- **Auth middleware must reject empty tokens.** `hmac.compare_digest("", "")` returns `True`, so an empty `API_TOKEN` / `MD_API_TOKEN` silently disables auth. Every auth middleware must `if not _TOKEN: return HTTP 500` **before** reaching `compare_digest`. `API_TOKEN` is in `required_env` for deploy/sync — CLI blocks deployment if missing, and refuses a token under 32 characters: nothing limits the guesses against a bearer route. **Compare bytes, made with `encode_request_text()`** (`relay_core/request_text.py`; in another service `text.encode("utf-8", "surrogatepass")`): `compare_digest` raises for text with a character outside ASCII, and a plain `encode()` raises for a header with a byte that is not UTF-8, which aiohttp hands over as a character no codec accepts. Either way the request of anyone ends as a 500 with a traceback in the log. The same holds for whatever else of a request is compared or hashed: a session cookie, a path. Test it with a request written as raw bytes (`b"Authorization: Bearer \xe9"`): no HTTP client sends one.

## Type Safety (MANDATORY)

- **Python >= 3.11.** Uses `X | None` union syntax natively (no `from __future__ import annotations`). Docker images use Python 3.11, named by its full version and the digest of the image.
- **Run `make typecheck`, `make test`, and `make lint` after every code change.** Non-negotiable before deploying. mypy + ruff + pytest must all pass. `make typecheck` also runs `tsc --noEmit` on `types/typescript/`. All three also cover the web console UI in `services/console_ui/` (tsc, Vitest, ESLint) and `services/user_code_sandbox/` (tsc, node:test, ESLint), which need Node.js and install their npm dependencies on first use.
- **Run E2E tests after modifying any E2E test OR infrastructure file** (`docker-compose*.yml`, `Dockerfile`, `Caddyfile`, anything under `infra/`). Workflow:
  1. `make e2e-up` — start the stack (idempotent).
  2. `make e2e-run` — run tests.
  3. Fix code → `make e2e-run` → repeat. Volume mounts keep code in sync — no rebuild.
  4. `make e2e-down` — tear down **only after all tests pass**, never between iterations.
- **Every Python file must be covered by `make typecheck`.** New service/package/standalone script → add to the mypy invocation in the Makefile. Files inside an existing whole-directory target (`cli/`, `services/relay_core/`) are covered automatically.
- **Register new modules in `pyproject.toml`.** When adding a new Python service/package under `services/` or `types/python/`: add to (1) `tool.pytest.ini_options.testpaths`, (2) `tool.ruff.src`, (3) `tool.ruff.lint.isort.known-first-party`, (4) Makefile `lint:` and `typecheck:` targets. Exception: `cli/` is already covered as a whole directory.
- After modifying any model in `services/shared/models.py`, `services/relay_core/notifier/models.py`, `services/relay_core/relay_models.py`, `services/relay_core/console/models.py`, `services/relay_core/user_code_sandbox/context.py`, `services/relay_core/notifier/webhook/settings.py`, `services/relay_core/notifier/google_sheet/settings.py`, or `services/market_data/models/dividends.py`, run `make types` to regenerate TypeScript + Python type packages.
- **Always verify type safety by breaking it first.** After any refactor that touches types, deliberately introduce a type error, run `make typecheck`, confirm it **fails**. Then revert and confirm it passes. Never assume mypy catches something — prove it.
- **Avoid `dict[str, Any]` round-trips.** Never `model_dump()` → `dict` → `Model(**data)` — mypy can't type-check `**dict[str, Any]`. Use explicit kwargs or `model_copy(update=...)`.
- **Prefer strict `Literal` over bare `str` on Pydantic models.** Financial code demands precision — `str` silently accepts typos. Use existing `Literal` types (`BuySell`, `OrderType`, `AssetClass`) when the value set is known. Fall back to `str` only when the external source is genuinely unbounded — document why inline.
- **No `# type: ignore` without justification.** Fix the root cause: annotation, import, widening, or `cast()`. If truly unavoidable (untyped third-party lib): `# type: ignore[attr-defined] # ib_async.Foo has no stubs`. Bare `# type: ignore` is never acceptable.
- **Use `cast()` instead of `# type: ignore[arg-type]`.** When passing a mock or compatible object where mypy expects a concrete type, `cast(TargetType, mock)` — not `# type: ignore`. `cast()` preserves downstream type-checking; `# type: ignore` silently disables it.
- **Use `@overload` for sentinel-default patterns.** When a function accepts an optional default via a sentinel (`_UNSET = object()`), express the two signatures via `@overload` instead of `# type: ignore` on the return. Use `cast()` in the impl body.

## Pydantic Best Practices

- **`Field(default_factory=list)`** for mutable defaults — only when genuinely optional. Never bare `[]` or `{}`.
- **Do not add defaults to fields that are always populated.** A default (`= 0`, `= Field(default_factory=list)`) makes the field optional in the generated JSON Schema / TypeScript (`fillCount?: number`). Only use defaults for fields that are legitimately absent in some cases.
- **`ConfigDict(extra="forbid")`** on external-contract models (webhook payloads, API responses). Produces `additionalProperties: false` in JSON Schema, keeping generated TS strict.
- **Docstrings claiming "never raises"** must match the impl — wrap any call that can throw (e.g. `ET.fromstring()`) in try/except and return errors via the result tuple.

## Error Handling (MANDATORY)

- **Every error must produce a clear, actionable message.** Explain _what_ failed and _why_. Include context: operation, input identifier, upstream status. Never raise a generic "something went wrong".
- **API responses must never leak internal details.** Return structured error JSON with appropriate HTTP status and a human-readable `error` field. Never expose tracebacks, file paths, or internal class names to callers. Log full exception server-side at `error`/`exception`.
- **Isolate failures.** When dispatching to multiple backends/services, wrap each call in `try/except Exception`, log, continue. A single broken notifier must not crash the poll cycle.
- **Never silently swallow errors.** Every `except` must log (`log.exception(...)`) or re-raise. Bare `except: pass` is never acceptable.
- **`log.exception()` for unexpected errors** (auto-includes traceback at ERROR). Reserve `log.error()` for known/expected failures where a traceback is noise.
- **Distinguish recoverable from fatal.** Network timeouts → log, retry, skip. Missing config / corrupted state → fail fast with `raise SystemExit(msg)` or `die()`. Never limp along.
- **`SystemExit` must carry a descriptive message.** Never `raise SystemExit(1)` — callers that catch (e.g. `validate_notifier_env()`) lose all context. Always `raise SystemExit("Notifier 'webhook' requires env vars: WEBHOOK_SECRET")`.
- **Env var parsing must fail fast, not fall back silently.** Wrap `int()`/`float()` in `try/except ValueError: raise SystemExit(f"Invalid VAR={raw!r} — must be an integer")`. Fall back only on _missing_ vars (intentional default), never on _invalid_ values.
- **Validate at system boundaries, trust internally.** Validate at the entry point (API payloads, env vars, webhook data, Flex XML). Once validated, internal code does not re-validate — types and Pydantic carry the guarantees.
- **Never assume a default for financial enum fields.** `BuySell.BUY if x == "buy" else BuySell.SELL` treats any non-buy value (typos, nulls, garbage) as SELL. Always enumerate every valid value explicitly and raise on unknown. Applies to trade direction, order type, asset class, etc.
- **`fee` is always positive (amount paid).** Industry standard (FIX, Alpaca, Coinbase, Kraken). IBKR Flex reports commissions as negative numbers; parsers normalize via `abs()`. Never store or forward negative fees.
- **`volume` and `cost` are signed deltas — adapters must never sign them.** `volume` is a position delta (buy +, sell −); `cost` is the opposite-signed cash delta (buy −, sell +); `price` is never signed. Forward the broker's native values; `_apply_sign_convention` (a `model_validator` on `Fill`/`Trade` in `services/shared/models.py`) re-signs from `side` and is idempotent. Brokers disagree — IBKR Flex signs `quantity` our way but reports `cost` as an inverted cost-basis delta, while the IBKR bridge and both Kraken paths send unsigned magnitudes — so centralising is what keeps a new adapter from inventing a fourth convention. **Every adapter needs a sell-side test asserting `volume < 0` and `cost > 0`**: a buy-only fixture passes under either convention, which is how a positive-volume `sell` reached production. Full table in [services/relays/CLAUDE.md](services/relays/CLAUDE.md).
- **Never silently drop rows with missing identifiers.** When parsing Flex XML / REST JSON / WS messages, if a required identifier (e.g. `execId`) is missing after all fallback chains, report a parse error and skip the row explicitly. Don't let it fall through to a later guard (like a dedup check on empty string) where the drop is invisible.
- **HTTP handlers must catch and map exceptions.** Every aiohttp route handler must have a top-level `try/except` returning structured JSON 500. Unhandled exceptions produce ugly default responses and can leak internals.
- **Include context in error messages.** Bad: `"Failed to fetch Flex report"`. Good: `"Failed to fetch Flex report: query 12345 — HTTP 500 from IBKR"`.

## Reliability (MANDATORY)

- **Mark-after-notify, never before.** `mark_processed_batch()` runs ONLY AFTER `notify()` succeeds. A crash between mark and notify silently drops fills — recorded as processed, webhook never sent, next cycle skips it. Unrecoverable data loss.
- **Correct pattern:** run `notify()` and `mark_processed_batch()` sequentially in the same execution context (same thread or same `asyncio.to_thread` call). If `notify()` raises, the fill stays unprocessed and is retried.
- **Never separate mark from notify with an `await` boundary.** In async code, an `await` between mark and notify allows the process to crash between them. Keep atomic inside one synchronous block.
- **Replay mode is the exception.** `poll --replay N` intentionally skips dedup — resends the last N fills without marking. By design for debugging/recovery.
- **With the deliveries db (web console on), "notify succeeds" means delivered or durably queued.** When one notifier fails with a retryable error while another succeeds, `notify()` commits a `retrying` row holding the payload to the deliveries db _before_ it returns, and only then are the fills marked. A retry that cannot be committed raises `RetryNotQueuedError` and nothing is marked. Never mark on a partial failure without that committed row, except where no retry is due: a non-retryable failure (such as a 4xx), or any failure with `DELIVERY_RETRY_DELAYS_S=none`, gets a best-effort `failed` row and the fills are marked. Never queue a retry of a webhook when every notifier failed (the fills stay unmarked and the engine re-sends them; queuing as well would send twice). **The trade queue is the exception**: for a notifier that is a `QueuedNotifier`, `notify()` commits the trades to the deliveries db in the state `waiting`, and that alone counts as handled, also when it is the only notifier, because the queue's worker writes them and the engine never does. Mark-after-notify still holds: nothing is marked before that commit, and a commit that fails raises `TradesNotQueuedError` and marks nothing. Details in [services/relay_core/CLAUDE.md](services/relay_core/CLAUDE.md).
- **SQLite commits must be explicit.** After any `INSERT`/`UPDATE`, call `conn.commit()` immediately. A crash without explicit commit loses the write silently.

## Concurrency Safety (MANDATORY)

- **Assume concurrency by default.** The relay is async (aiohttp). Any handler can be interrupted at an `await`. Before merging any code touching shared state, ask: "Can two callers interleave here? What breaks?"
- **Never use TOCTOU patterns with locks.** Do NOT check `lock.locked()` then `async with lock:` — another coroutine can acquire in between. The lock acquisition must BE the check. Use `asyncio.wait_for(lock.acquire(), timeout=0)` with `try/finally: lock.release()` to fail-fast, or accept `async with lock:` will queue. Applies to all shared-state guards (locks, DB transactions, file locks, semaphores, balance checks).
- **Never share a `sqlite3.Connection` across threads.** `sqlite3.Connection` is not thread-safe. With `asyncio.to_thread()`, either pass the connection into a single synchronous function that does all DB work in one thread, or use an `asyncio.Lock` to serialise. Two concurrent `to_thread()` calls touching the same connection cause intermittent `OperationalError` and data corruption.
- **Poller engine `to_thread` pattern: create connections inside the worker thread.** Do NOT create `sqlite3.Connection` on the event-loop thread and pass into `asyncio.to_thread(poll_once, conn, ...)` — even with `check_same_thread=False`, this is cross-thread use. Instead, `poll_once()` creates thread-local connections internally (via `init_dedup_db()` / `init_meta_db()`), closes them in `finally`. Callers pass only non-DB arguments.
- **Financial operations require extra scrutiny.** Any code path that places orders, moves money, or modifies account state must be reviewed for: race conditions, double-execution, partial failure (crash between two steps), idempotency.
- **Use `asyncio.to_thread(func, *args)` to offload blocking calls**, never `loop.run_in_executor(None, func, *args)` unless you need a custom Executor.
- **Use `asyncio.get_running_loop()`, never `asyncio.get_event_loop()`.** `get_event_loop()` is deprecated since 3.10 outside a running loop.
- **Schedule background tasks via `asyncio.get_running_loop().create_task(coro)`, not `asyncio.ensure_future(coro)`.** `ensure_future` can attach to a stale loop. Retain the returned `Task` in a tracking set with `task.add_done_callback(set.discard)` to prevent GC mid-run.
- **Tasks stored in a dict keyed by external IDs must clean up on completion.** A `dict[ID, asyncio.Task]` leaks completed `Task` references forever if entries are never removed. For non-repeating ID streams (e.g. Kraken `orderId`s) the leak is unbounded. Wire `task.add_done_callback(cleanup)`, and have `cleanup(task)` pop the entry **only when the dict slot still points at the finishing task** (so a cancelled task whose slot has already been replaced does not evict its replacement):

  ```python
  task = asyncio.create_task(...)
  task.add_done_callback(functools.partial(self._cleanup_task, key))
  self._tasks[key] = task

  def _cleanup_task(self, key: str, task: asyncio.Task) -> None:
      if self._tasks.get(key) is task:
          self._tasks.pop(key, None)
  ```

- **SQLite schema migrations must be PRAGMA-gated AND race-safe.** `init_db` runs on every connection open — including the listener's per-flush connection, called many times per second. A bare `ALTER TABLE ... ADD COLUMN` parses the statement, raises `OperationalError("duplicate column name")`, briefly contends for the writer lock every time. Two layers: (1) gate DDL behind a cheap read-only `PRAGMA table_info(<table>)` check so steady-state is read-only; (2) wrap the `ALTER TABLE` in `contextlib.suppress(sqlite3.OperationalError)` to handle the concurrent-migration race on first deploy. Pattern:

  ```python
  cols = {row[1] for row in conn.execute("PRAGMA table_info(processed_fills)")}
  if "order_id" not in cols:
      with contextlib.suppress(sqlite3.OperationalError):
          conn.execute("ALTER TABLE processed_fills ADD COLUMN order_id TEXT")
  ```

## Frequent Paths (MANDATORY)

A frequent path is code that runs again and again without anybody asking: a request the web console polls (`GET /console/api/notifiers` every 20 seconds and `GET /console/api/google/connections` every 5 minutes, for each open console), a job on a timer (the trade queue upkeep and the pause of failing notifiers every minute, the retry worker and the idle look of the queue's worker every 30 seconds), a poll cycle, and what runs for every message of a listener. A small cost there is paid for as long as the relay runs, so it is judged by what one pass does, not by what a change adds.

- **Know how often the code runs before writing it.** The interval is rarely next to the code: the console's refetch interval is in `services/console_ui/src/api/queries/`, a job's in its own module. When a function is reached from a frequent path, say so in its docstring.
- **A pass that has nothing to do only reads.** No write transaction, no `BEGIN IMMEDIATE`, no email and no log line at info when nothing changed. Look first, and take the write lock only when the read shows something to change; the write then repeats its whole condition inside the transaction (see "Never use TOCTOU patterns with locks").
- **Never build an object to read one of its settings.** A notifier, a relay or a client is built to be used. What a frequent path needs from a stored notifier, its record says (`trade_queue_settings`); add a property to the record when it does not.
- **Read each row once per pass, and give the result to the steps that need it.** Not one read per step, and not one read per helper that each takes the same row.
- **One connection to each database per pass**, opened and closed in the thread that uses it. Not one per item, and not one per statement. When the steps of a pass are in modules that do not know each other, `share_deliveries_connection()` and `share_console_db_connection()` have their `connect()` calls use one (`relay_core/versioned_db.py`). The rule that a connection never crosses a thread still holds.
- **Decrypt only what the path uses.** A value is decrypted to be read, so filter in SQL on a readable column (the owner, the type, a state) before rows are read, not in Python after every row was decrypted and validated.
- **A statement on a table that grows must be served by an index**, for its filter and for its order: `deliveries`, `processed_fills`, `trade_queue_parts`, `user_code_runs`. Never aggregate or scan all of an owner's rows on a frequent path. Check the plan (`EXPLAIN QUERY PLAN`) on a file that holds as many rows as the retention allows, not on the few rows of a test.
- **One log line at info per pass at most, with counts.** A line per fill, per notifier or per row is at debug. It also keeps identifiers out of the log (see "No logging of secrets or sensitive operational data").
- **No request to a broker, to Google or to the sandbox on a polled read.** What such a request returned is stored when it is made, and the poll reads the stored value.
- **Pin the count with a test.** A frequent path has a test that fails when a notifier is built, a second connection is opened, a row is read twice or a write transaction is taken on an idle pass. Put the old code back once and check that the test fails.
- **Measure before calling a cost large or small**, and report counts (notifiers built, connections, statements, values decrypted) before timings: below a millisecond a timing is noise. Building a notifier costs microseconds; a scan of a table that grows costs more every day.
- **None of this outranks the Reliability and Concurrency Safety rules.** A commit before a write, a read repeated inside a transaction and a connection per thread are requirements, not waste.

## Dependency Management

- **Runtime deps** (e.g. `services/relay_core/requirements.txt`) use exact pins (`==`). Builds must be reproducible. A package that the code imports itself is pinned there even when another package brings it (`yarl`, which `aiohttp` needs).
- **`requirements-dev.txt`** contains only dev-only tools (mypy, pytest, ruff). Runtime deps (`pydantic`, `httpx`, etc.) belong exclusively in the service's `requirements.txt`. Both files are installed together by CI / `make setup`. Never add a runtime dep to `requirements-dev.txt` — would create duplicate Dependabot PRs.
- **When adding a new dependency**, pin immediately. Runtime: exact pin in service `requirements.txt`. Dev: major-version constraint (`>=X,<X+1`) in `requirements-dev.txt`.
- **All services pinning the same dependency must use the same version.** Check existing pins: `grep -r 'aiohttp==' services/*/requirements.txt`.
- **The relay image builds SQLite from its source** (`services/relay_core/Dockerfile`), because Debian's package has a bug that can corrupt a database in write-ahead mode (the "WAL-reset bug", fixed in 3.51.3). The version, the address and the published SHA3-256 of the source are pinned there, and the build stops if the hash differs or if Python loads another version. Dependabot does not see it: when SQLite publishes a release that fixes something the relay uses, change the three values by hand. Never go back to the base image's library, and never go below 3.51.3. A new image that opens a SQLite file in write-ahead mode from several threads or processes needs the same stage.
- **Every image is named by its full version and its digest**, in each `image:` of a compose file and each `FROM` of a Dockerfile (`caddy:2.11.9-alpine@sha256:…`): a tag such as `2-alpine` or `3.11-slim` moves, and a machine keeps the image it once pulled under it. Read the digest of the multi-platform image from the registry (`docker buildx imagetools inspect <image>:<tag>`), never from memory. The three Python images (`relay_core`, `market_data`, `debug`) name the same version and digest, and Dependabot updates them in one pull request (one `docker` entry with `directories` in `.github/dependabot.yml`). A new Dockerfile needs its directory there. `cli/test_container_images.py` fails on a tag without a digest, on Python images that differ, and on a directory that Dependabot does not read. Never go back to a tag without a digest.
- **The user code sandbox image names Node by its full version and the digest of the image** (`services/user_code_sandbox/Dockerfile`), because it runs hostile code: a tag such as `26-slim` moves, and a machine keeps the image it once pulled under it. Dependabot proposes each new version. The supervisor refuses to start on a Node older than `MIN_NODE_VERSION` (`services/user_code_sandbox/src/limits.ts`): when a Node release fixes something that a run uses, raise that value in the same change. Never go back to a tag without a digest.

## Code Style

- Python: `logging` module, f-strings, `aiohttp` for async HTTP in services, `httpx` for sync HTTP client in the poller engine.
- CLI: stdlib only (`subprocess`, `urllib.request`, `json`, `os`). No third-party deps. Lazy dispatch via `importlib.import_module`.
- Terraform: secrets marked `sensitive = true` in `variables.tf`.

### Naming (MANDATORY)

Applies to every language in the repo — Python, TypeScript, Makefile, config. A name must tell a reader what the thing **is** or what it **does**, without opening its definition.

- **Name the thing, not a metaphor for it.** Say it in the plain words you would use to explain it. The console once called "the relays that have no enabled notifier" a `DeliveryGap`: nobody could tell what was missing. It is now `RelaysWithoutNotifier`.
- **Do not reuse a word that already means something else in the codebase or its libraries.** "gap" is a Mantine spacing prop, "route" means Caddy and React Router routes, "relay", "notifier", "fill" and "trade" are domain terms with one meaning each. Check before coining a term.
- **A name must not promise something the code does not return.** `getRelayNotifiers()` reads as "the notifiers of a relay"; a function that returns the relays lacking one is `findRelaysWithoutNotifier()`.
- **Functions start with a verb that says what they do** (`find…`, `describe…`, `build…`, `validate…`, `to…Payload`); booleans read as a statement (`isEnabled`, `hasSecret`); types and classes are nouns for what they hold.
- **Use one word family for one concept, everywhere**: file, type, function, variable, prop, test titles, comments and docs. `relaysWithoutNotifier.ts` holds `RelaysWithoutNotifier`, `findRelaysWithoutNotifier()` and `relaysLeftWithoutNotifier()`. Renaming a concept means renaming all of them in the same change.
- **Prefer a longer clear name to a short vague one.** Leave a qualifier out only when it would make the name unwieldy, and then state it in the doc comment (`RelaysWithoutNotifier` means without an _enabled_ notifier).
- **No abbreviations beyond the domain's own** (`fx`, `id`, `url`, `ws` are fine; `cfg2`, `tmpRes`, `mgr` are not). Single letters only as loop indices or in one-line lambdas.

## Sibling Project: ibkr_bridge

This project and its sibling `ibkr_bridge` share the same CLI deploy/destroy/sync infrastructure pattern. **Any change to `cli/core/deploy.py`, `cli/core/destroy.py`, or `cli/core/sync.py` here must be mirrored in the sibling project, and vice versa.** This includes Terraform state management, reserved IP handling, rsync exclusions, env file push logic, and compose startup commands. When you modify CLI core logic here, explicitly remind the user to apply the equivalent change to `ibkr_bridge`, and offer to do it in the same session.

---

**Maintenance note.** Each directory `CLAUDE.md` has a Copilot mirror at `.github/instructions/<slug>.instructions.md` with an `applyTo:` glob — the slug is hyphenated path (`relays-ibkr`), not necessarily a single directory name. Root rules also mirror to `.github/copilot-instructions.md`. When editing any `CLAUDE.md`, update its mirror in the same commit. See [docs/INSTRUCTION_FILES.md](docs/INSTRUCTION_FILES.md) for the full layout and sync rules.
