# RelayPort — Project Guidelines

RelayPort is a **relay between broker accounts**: a common interface that bridges multiple brokers (currently IBKR and Kraken) to outbound notification layers (currently webhooks). Current flow: Broker → User (trade fill events). Future: User → Broker (order placement).

These are the **always-on rules**. Path-scoped rules live in `.github/instructions/*.instructions.md` (loaded for matching files only). Architectural prose lives in [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md).

## Code Quality (MANDATORY)

- **Always apply best practices by default.** Use idiomatic Python naming, file organization, and patterns. When a clearly better approach exists, use it directly — don't ask permission.
- **NEVER use deprecated APIs.** Examples: `asyncio.get_event_loop()` → `asyncio.get_running_loop()`; `datetime.utcnow()` → `datetime.now(UTC)`; Pydantic v1 `parse_obj` / `dict()` → v2 `model_validate` / `model_dump`. Scan docs for "deprecated" before relying on anything new. A deprecation warning in CR is a regression — fix the call, don't suppress.
- **No unused imports.** After any edit, verify every `import` is used. Remove what isn't.
- **No `__all__`.** All imports are explicit (`from module import X`); star-imports are never used.
- **No `assert` for runtime guards.** `assert` is stripped under `python -O`. Use `if … raise RuntimeError(...)` (or `die()`) for invariants that must hold at runtime.
- **Run `make lint` after every code change.** Ruff enforces unused imports, import ordering, unused variables, bugbear pitfalls, modern idioms. `make lint FIX=1` auto-fixes safe issues. It also formats, with Prettier, the web console (`services/console_ui/`), the user code sandbox (`services/user_code_sandbox/`) and **every Markdown file** of the repo (`make markdown-format`) — it rewrites those files — and CI fails if lint or tests leave any `git diff`. So run it after editing a `.md` file too: a table you aligned by hand, or did not align, is rewritten.
- **Centralise env var reads into typed getter functions.** Each env var is read in exactly one place — a getter in the module that owns it. Getters apply `.strip()` and type conversion. Never call `os.environ.get()` inline outside a getter.
- **Getters must validate and fail fast.** Every getter must validate and `raise SystemExit("<descriptive message>")` on bad input. Wrap `int()`/`float()` in `try/except ValueError`. Check emptiness on required strings. Callers should never have to validate a getter's return value.
- **Prefer pure functions over side-effect functions.** Never write `apply_*()` / `set_*()` that silently mutates `os.environ`, globals, or module-level caches. Compute and return; let the caller decide. If unavoidable, add an inline comment at every call site: `# Mutates X to enable Y`.
- **Never bulk-set `os.environ` with empty-string fallbacks.** `os.environ[key] = env(name, "")` silently overrides downstream defaults with empty strings. Only export when source is present and non-empty; `os.environ.pop(key, None)` otherwise.
- **Verify Markdown table integrity after every edit.** Count column dividers on changed row(s) AND header/separator rows — all must match. Known failure modes: (1) bare `|` inside a cell splits the row — escape as `\|` or rewrite; (2) extra `| ----- |` in separator. Sanity check: `awk -F'\|' 'NR>=START && NR<=END { print NR": "NF" cells" }' file.md`.
- **Update README.md when changing public interfaces.** CLI commands, Makefile targets, API endpoints, env vars.
- **Update CONTRIBUTING.md when the project's shape changes.** It is how an outside developer learns how RelayPort is built. A new, renamed or removed service, package or make target, or a change in how the parts work together, updates its architecture section, diagrams, command list and structure in the same change.
- **Update the `add-relay-adapter` skill when what an adapter needs changes.** It is the checklist for the next broker, and nothing fails when it is out of date. In the same change, update `.claude/skills/add-relay-adapter/SKILL.md` whenever you add something to one adapter that every adapter needs (a file, a test, a function), change the contract (`BrokerRelay`, `PollerConfig`, `ListenerConfig`, `Fill`, `Trade`), or add a table or list with one entry per broker, wherever it is. Something added to both `ibkr/` and `kraken/` is the usual sign.

## Security Rules (MANDATORY)

- **No hardcoded credentials.** Use env vars (`.env`, `TF_VAR_*`). Never real values in source.
- **No hardcoded IPs.** Use `DROPLET_IP` from `.env.droplet`. In docs use `1.2.3.4` as placeholder.
- **No hardcoded domains.** Use `example.com` variants in docs and code; runtime via `SITE_DOMAIN`.
- **No email addresses or personal info.** Use `UXXXXXXX` for IBKR account examples.
- **No developer-machine paths.** Never `/Users/john/…` or `C:\Users\john\…` in committed files. Reference sibling projects by name only.
- **No logging of secrets or sensitive operational data.** Never `log.info()` tokens, passwords, keys, account IDs, account aliases, IPs, domains, or email addresses (mask them — see `alerter._mask_email`). Never log full model dumps at `info` — use `log.debug` with field exclusion: `log.debug("Trade: %s", trade.model_dump_json(exclude={"accountId", "acctAlias"}))`. Prefer counts, symbols, statuses.
- **`.env`, `.env.droplet`, `.env.relays`, `.env.local`, `*.tfvars`, `.env.test` are gitignored.** Never commit them. The encryption key directories (`.secrets/`, `.secrets.local/`, `.secrets.test/`) are gitignored too: never read a key file into a log, an error or a test fixture.
- **Raw Flex XML dumps must never be committed.** Sanitize via `make ibkr-flex-refresh` (or `services/relays/ibkr/fixtures/sanitize.py`). Intermediate `services/relays/ibkr/fixtures/raw.xml` is gitignored. Only `activity_flex_sample.xml` and `trade_confirm_sample.xml` are committed.
- **Terraform state is gitignored** — `terraform.tfstate` contains SSH keys and IPs.
- **Log a request's path only through `describe_request_path()`** (`relay_core/request_path.py`): as it was sent, and cut. Never log `request.path`: decoded it can hold a line break, and its length is the sender's choice.
- **Auth middleware must reject empty tokens.** `hmac.compare_digest("", "")` returns `True`, so empty `API_TOKEN` / `MD_API_TOKEN` silently disables auth. Check `if not _TOKEN: return HTTP 500` **before** `compare_digest`. `API_TOKEN` is in `required_env` for deploy/sync, which refuse a token under 32 characters. Compare bytes made with `encode_request_text()` (`relay_core/request_text.py`), never a plain `encode()`: it raises for a header with a byte that is not UTF-8, as `compare_digest` does for text outside ASCII. Same for a session cookie that is hashed. Test with a request written as raw bytes.

## Type Safety (MANDATORY)

- **Python >= 3.11.** Uses `X | None` natively (no `from __future__ import annotations`). Docker uses Python 3.11, named by version and digest.
- **Run `make typecheck`, `make test`, and `make lint` after every code change.** Non-negotiable before deploying. mypy + ruff + pytest must all pass. All three also cover the web console UI in `services/console_ui/` (tsc, Vitest, ESLint) and `services/user_code_sandbox/` (tsc, node:test, ESLint), which need Node.js and install their npm dependencies on first use.
- **Run E2E tests after modifying any E2E test OR infrastructure file** (`docker-compose*.yml`, `Dockerfile`, `Caddyfile`, anything under `infra/`). Workflow: `make e2e-up` → `make e2e-run` → fix → repeat → `make e2e-down` only after pass.
- **Every Python file must be covered by `make typecheck`.** New module → add to the mypy invocation in Makefile. Files inside an existing whole-directory target (`cli/`, `services/relay_core/`) are covered automatically.
- **Register new modules in `pyproject.toml`** (`testpaths`, `tool.ruff.src`, `known-first-party`, Makefile `lint:`/`typecheck:`). Exception: `cli/` is already whole-directory.
- After modifying any model in `services/shared/models.py`, `services/relay_core/notifier/models.py`, `services/relay_core/relay_models.py`, `services/relay_core/console/models.py`, `services/relay_core/user_code_sandbox/context.py`, `services/relay_core/notifier/webhook/settings.py`, `services/relay_core/notifier/google_sheet/settings.py`, or `services/market_data/models/dividends.py`, run `make types`.
- **Always verify type safety by breaking it first.** After refactoring types, introduce a deliberate type error, run `make typecheck`, confirm it **fails**. Then revert. Never assume mypy catches something — prove it.
- **Avoid `dict[str, Any]` round-trips.** No `model_dump()` → `dict` → `Model(**data)`. Use explicit kwargs or `model_copy(update=...)`.
- **Prefer strict `Literal` over bare `str` on Pydantic models.** Use `BuySell`, `OrderType`, `AssetClass`, etc. when the value set is known. Fall back to `str` only when the external source is genuinely unbounded — document why.
- **No `# type: ignore` without justification.** Fix the root cause. Suppression is only acceptable with a reason: `# type: ignore[attr-defined] # ib_async.Foo has no stubs`.
- **Use `cast()` instead of `# type: ignore[arg-type]`.** Preserves downstream type-checking; `# type: ignore` silently disables it.
- **Use `@overload` for sentinel-default patterns.** Express the two signatures via `@overload` instead of `# type: ignore` on the return. Use `cast()` in the impl body.

## Pydantic Best Practices

- **`Field(default_factory=list)`** for mutable defaults — only when genuinely optional. Never bare `[]` or `{}`.
- **No defaults on always-populated fields.** A default makes the field optional in JSON Schema / TS (`fillCount?: number`). Defaults only for fields that are legitimately absent.
- **`ConfigDict(extra="forbid")`** on external-contract models (webhook payloads, API responses). Produces `additionalProperties: false`.
- **Docstrings claiming "never raises"** must match the impl. Wrap calls that can throw (e.g. `ET.fromstring()`) in try/except and return errors via the result tuple.

## Error Handling (MANDATORY)

- **Every error must produce a clear, actionable message.** Explain _what_ failed and _why_. Include context. Never raise generic "something went wrong".
- **API responses must never leak internal details.** Return structured error JSON with appropriate HTTP status. Never expose tracebacks, paths, or class names to callers. Log full exception server-side.
- **Isolate failures.** When dispatching to multiple backends/services, wrap each call in `try/except Exception`, log, continue. A single broken notifier must not crash the poll cycle.
- **Never silently swallow errors.** Every `except` must `log.exception(...)` or re-raise. Bare `except: pass` is never acceptable.
- **`log.exception()` for unexpected errors** (auto-includes traceback at ERROR). `log.error()` for known/expected failures where traceback is noise.
- **Distinguish recoverable from fatal.** Network timeouts → log, retry, skip. Missing config → fail fast with `raise SystemExit(msg)` or `die()`. Never limp along.
- **`SystemExit` must carry a descriptive message.** Never `raise SystemExit(1)` — callers that catch lose all context. Always include a reason.
- **Env var parsing must fail fast.** Wrap `int()`/`float()` in `try/except ValueError: raise SystemExit(...)`. Fall back only on _missing_ vars, never on _invalid_ values.
- **Validate at system boundaries, trust internally.** Validate at the entry point (API payloads, env vars, webhook data, Flex XML). Once validated, internal code does not re-validate.
- **Never assume a default for financial enum fields.** `BuySell.BUY if x == "buy" else BuySell.SELL` treats any non-buy value as SELL — including typos and nulls. Enumerate every valid value explicitly and raise on unknown.
- **`fee` is always positive (amount paid).** Industry standard. IBKR reports negative numbers; parsers normalize via `abs()`. Never store or forward negative fees.
- **`volume` and `cost` are signed deltas — adapters must never sign them.** `volume` is a position delta (buy +, sell −); `cost` is the opposite-signed cash delta (buy −, sell +); `price` is never signed. Forward the broker's native values; `_apply_sign_convention` (a `model_validator` on `Fill`/`Trade` in `services/shared/models.py`) re-signs from `side` and is idempotent. Brokers disagree — IBKR Flex signs `quantity` our way but reports `cost` as an inverted cost-basis delta, while the IBKR bridge and both Kraken paths send unsigned magnitudes. **Every adapter needs a sell-side test asserting `volume < 0` and `cost > 0`**: a buy-only fixture passes under either convention, which is how a positive-volume `sell` reached production. Full table in `.github/instructions/relays.instructions.md`.
- **Never silently drop rows with missing identifiers.** Report a parse error and skip explicitly. Don't fall through to a later guard where the drop is invisible.
- **HTTP handlers must catch and map exceptions.** Every aiohttp route handler must have a top-level `try/except` returning structured JSON 500.
- **Include context in error messages.** Bad: `"Failed to fetch Flex report"`. Good: `"Failed to fetch Flex report: query 12345 — HTTP 500 from IBKR"`.

## Reliability (MANDATORY)

- **Mark-after-notify, never before.** `mark_processed_batch()` runs ONLY AFTER `notify()` succeeds. A crash between mark and notify silently drops fills permanently. Run them sequentially in the same execution context (same thread or same `asyncio.to_thread` call).
- **Never separate mark from notify with an `await` boundary.** Keep atomic inside one synchronous block.
- **Replay mode is the exception.** `poll --replay N` intentionally skips dedup — by design for debugging.
- **With the deliveries db (web console on), "notify succeeds" means delivered or durably queued.** When one notifier fails with a retryable error while another succeeds, `notify()` commits a `retrying` row holding the payload to the deliveries db _before_ it returns, and only then are the fills marked. A retry that cannot be committed raises `RetryNotQueuedError` and nothing is marked. Never mark on a partial failure without that committed row, except where no retry is due: a non-retryable failure (such as a 4xx), or any failure with `DELIVERY_RETRY_DELAYS_S=none`, gets a best-effort `failed` row and the fills are marked. Never queue a retry of a webhook when every notifier failed (the fills stay unmarked and the engine re-sends them; queuing as well would send twice). **The trade queue is the exception**: for a notifier that is a `QueuedNotifier`, `notify()` commits the trades to the deliveries db in the state `waiting`, and that alone counts as handled, also when it is the only notifier, because the queue's worker writes them and the engine never does. Mark-after-notify still holds: nothing is marked before that commit, and a commit that fails raises `TradesNotQueuedError` and marks nothing. Details in `relay_core.instructions.md`.
- **SQLite commits must be explicit.** After any `INSERT`/`UPDATE`, call `conn.commit()` immediately.

## Concurrency Safety (MANDATORY)

- **Assume concurrency by default.** The relay is async (aiohttp). Any handler can be interrupted at an `await`. Before merging any code touching shared state, ask: "Can two callers interleave?"
- **Never use TOCTOU patterns with locks.** Do NOT check `lock.locked()` then `async with lock:`. The lock acquisition must BE the check. Use `asyncio.wait_for(lock.acquire(), timeout=0)` with `try/finally: lock.release()` to fail-fast, or accept `async with lock:` will queue. Applies to all shared-state guards.
- **Never share a `sqlite3.Connection` across threads.** Not thread-safe. With `asyncio.to_thread()`, either pass the connection into a single sync function that does all DB work in one thread, or use an `asyncio.Lock` to serialise.
- **Poller `to_thread` pattern: create connections inside the worker thread.** Do NOT create `sqlite3.Connection` on the event-loop thread and pass it into `asyncio.to_thread(poll_once, conn, ...)`. Instead, `poll_once()` creates thread-local connections via `init_dedup_db()` / `init_meta_db()`, closes them in `finally`.
- **Financial operations require extra scrutiny.** Order placement, money movement, account state — review for races, double-execution, partial failure, idempotency.
- **Use `asyncio.to_thread(func, *args)` to offload blocking calls**, never `loop.run_in_executor(None, func, *args)` unless you need a custom Executor.
- **Use `asyncio.get_running_loop()`, never `asyncio.get_event_loop()`** (deprecated since 3.10).
- **Schedule background tasks via `asyncio.get_running_loop().create_task(coro)`**, not `asyncio.ensure_future(coro)`. Retain the returned `Task` in a tracking set with `task.add_done_callback(set.discard)` to prevent GC mid-run.
- **Tasks stored in a dict keyed by external IDs must clean up on completion.** Wire `task.add_done_callback(cleanup)`. `cleanup(task)` pops the entry **only when the dict slot still points at the finishing task** (so a cancelled task whose slot has been replaced does not evict its replacement):

  ```python
  task = asyncio.create_task(...)
  task.add_done_callback(functools.partial(self._cleanup_task, key))
  self._tasks[key] = task

  def _cleanup_task(self, key: str, task: asyncio.Task) -> None:
      if self._tasks.get(key) is task:
          self._tasks.pop(key, None)
  ```

- **SQLite schema migrations must be PRAGMA-gated AND race-safe.** Two layers: (1) gate DDL behind a cheap `PRAGMA table_info(<table>)` read so steady-state stays read-only; (2) wrap the `ALTER TABLE` in `contextlib.suppress(sqlite3.OperationalError)` for the first-deploy race. Pattern:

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

- **Runtime deps** use exact pins (`==`). Builds must be reproducible. Pin a package the code imports itself even when another brings it (`yarl`).
- **`requirements-dev.txt`** contains only dev-only tools (mypy, pytest, ruff). Runtime deps belong in service `requirements.txt` exclusively. Both installed together — never duplicate.
- **New dep** → pin immediately. Runtime: exact (`==`) in service file. Dev: major-version (`>=X,<X+1`).
- **All services pinning the same dep must use the same version.** Check: `grep -r 'aiohttp==' services/*/requirements.txt`.
- **The relay image builds SQLite from its source** (`services/relay_core/Dockerfile`): Debian's package has the "WAL-reset bug" (fixed in 3.51.3). Version, address and SHA3-256 are pinned there; the build stops on another hash or if Python loads another version. Dependabot does not see it: update the three values by hand. Never go back to the base image's library or below 3.51.3. A new image that opens a SQLite file in write-ahead mode from several threads or processes needs the same stage.
- **Every image is named by its full version and its digest** (`image:` and `FROM`): a tag moves. Read the digest with `docker buildx imagetools inspect`. The three Python images name the same one, and Dependabot updates them in one pull request. A new Dockerfile needs its directory in `.github/dependabot.yml`. `cli/test_container_images.py` checks it.
- **The user code sandbox image names Node by its full version and the digest of the image** (`services/user_code_sandbox/Dockerfile`): it runs hostile code, and a tag such as `26-slim` moves. Dependabot proposes each new version. The supervisor refuses to start below `MIN_NODE_VERSION` (`services/user_code_sandbox/src/limits.ts`): raise it when a Node release fixes something that a run uses. Never go back to a tag without a digest.

## Code Style

- Python: `logging` module, f-strings, `aiohttp` for async HTTP, `httpx` for sync HTTP in the poller engine.
- CLI: stdlib only. No third-party deps. Lazy dispatch via `importlib.import_module`.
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

This project and its sibling `ibkr_bridge` share the same CLI deploy/destroy/sync infrastructure pattern. Any change to `cli/core/deploy.py`, `cli/core/destroy.py`, or `cli/core/sync.py` here must be mirrored in `ibkr_bridge`, and vice versa.

## Maintenance of this file

This file is the always-on Copilot mirror of the root `CLAUDE.md` (Claude Code's repo-wide instruction file). Per-directory rules also have paired mirrors at `.github/instructions/<slug>.instructions.md` with `applyTo:` globs. **When editing any `CLAUDE.md`, update its corresponding Copilot mirror in the same commit** — rule content must stay in sync; presentation may differ slightly (see `docs/INSTRUCTION_FILES.md` for the full layout and the allowed divergences).
