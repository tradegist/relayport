---
name: add-relay-adapter
description: Step-by-step procedure to add a new broker relay adapter (after IBKR/Kraken). Use when the user asks to "add a new broker", "support relay X", "add Kraken/Binance/etc", or otherwise indicates a new broker integration. Covers the full 11-step contract from shared types through tests and README.
---

# Adding a new relay adapter — step-by-step

Use the existing `ibkr` and `kraken` relays as reference implementations. IBKR demonstrates a complex adapter (XML polling + bridge WS with two event types); Kraken demonstrates a simpler one (JSON REST polling + native WS with token-based auth).

To find every place that names a broker, search for the simpler one: `git grep -n -i kraken`. If a place is missing below, add it here.

## 1. Update the lists of brokers

In `services/shared/models.py`:

- Add the relay name to `RelayName` (e.g. `Literal["ibkr", "kraken", "newbroker"]`).
- Add any new source identifiers to `Source` (e.g. `"newbroker_rest"`, `"newbroker_ws"`).
- Run `make types`: both are part of the exported TypeScript and Python types.

Outside it, two tables have one entry per broker:

- `_REAL_TIME_SOURCE` in `services/relay_core/routes/fake_fill.py`: the `source` of a real-time fill. Without it, a unit test and `make fake-fill RELAY=<name>` fail.
- `BROKER_LABELS` in `services/console_ui/src/notifiers/format.ts`: the broker's name for people. Without it, `make typecheck` fails.

## 2. Create the relay adapter package (`services/relays/<name>/`)

- `__init__.py` — must export `build_relay(relay_id: RelayId, notifiers: list[BaseNotifier]) -> BrokerRelay`. This is the only contract the registry requires.
- Add broker-specific TypedDicts for raw API shapes (e.g. `<name>_types.py`).
- Add a REST client if the broker has a REST API (e.g. `rest_client.py`).
- Add a WS parser if the broker has a WebSocket API (e.g. `ws_parser.py`).

## 3. Implement `build_relay()` — must return a `BrokerRelay` with:

- `id`: the `relay_id` argument, unchanged. Every key of the relay is built from it, so anything the adapter persists or keeps in memory (a resume cursor, a cache) must be keyed on it too, never on the broker name.
- `broker`: the adapter's own name (must match `RelayName`). It is the `broker` field of the webhook payloads.
- `name`: pass `relay_id` (a relay defined in env has no label of its own).
- `notifiers`: pass through from the argument.
- `poller_configs`: list of `PollerConfig` (can be empty if listener-only). Each needs:
  - `fetch: Callable[[], str]` — returns raw data (JSON string, XML, etc.); raises `relay_core.FetchError` on failure. The message reaches logs and the operator's outage alert verbatim, so name the failing step and the broker's error (`"Flex SendRequest failed: [1012] Token has expired"`) and never include credentials — redact any URL that carries them. Wrap only expected failures (HTTP, API errors, bad response shape); let programming errors propagate with their traceback. Raise the subclass `relay_core.FetchConfigError` when the broker rejects the configuration itself (expired/invalid credentials, invalid query, IP restriction) — retrying cannot succeed, so the poller alerts the operator on the first one. Classify from the broker's documented error codes, not message text (see `_NEEDS_ACTION_CODES` in `relays/ibkr/flex_fetch.py`).
  - `parse: Callable[[str], tuple[list[Fill], list[str]]]` — parses raw data into (fills, errors).
  - `interval: int` — poll interval in seconds.
- `listener_config`: a `ListenerConfig` or `None` (can be None if poller-only). Needs:
  - `connect: Callable[[aiohttp.ClientSession], Awaitable[aiohttp.ClientWebSocketResponse]]` — async callback that connects, authenticates, subscribes, and returns a ready-to-read websocket. The engine handles reconnection with exponential backoff; this callback is called on each reconnect.
  - `on_message: Callable[[dict], Awaitable[list[OnMessageResult]]]` — parses a WS JSON dict into a list of `OnMessageResult`. Each has four fields:
    - `fill: Fill | None` — parsed fill, or `None` to skip.
    - `mark: bool` — `True` routes through dedup+notify+mark; `False` is fire-and-forget (no dedup, no mark) for preliminary events.
    - `error: str | None` — human-readable reason a fill was dropped (`fill=None`). Surfaced in the webhook payload's `errors`.
    - `order_complete: bool` — `True` on the fill event that closes its order. Debounce buffer flushes that orderId immediately. Leave `False` if the broker exposes no per-order lifecycle signal.
  - `event_filter: Callable[[dict], bool]` — return True for events that should reach `on_message`, False to skip (heartbeats, subscription acks).
  - `max_fill_age_s: int` and `retry_delays_s: tuple[int, ...]` — the engine's delivery policy. Pass `get_max_fill_age_s("<name>")` and `get_retry_delays_s("<name>")`, so that the env vars apply.
  - `debounce_ms: int` — optional debounce buffer (0 = disabled). Per-orderId; one order's fills never delay another order's flush.
  - `health_check: Callable[[aiohttp.ClientSession], Awaitable[str | None]] | None` — optional. Needed only when the WS source relays another connection it can lose while the socket stays open (ibkr_bridge → IB Gateway). Return `None` when healthy, else a credential-free reason. The engine already tracks its own WS state; outage alerts for pollers and listeners need no adapter code.
- `on_start`, `dedup_aliases`, `book_trade_key` — optional hooks, `None` unless the broker needs them:
  - `on_start(ctx: StartupContext)` — runs before the event loop starts, e.g. to register a log filter that hides a credential.
  - `dedup_aliases(exec_id) -> list[str]` — the other ids the broker's second feed gives the same execution (IBKR combo legs). See step 9.
  - `book_trade_key(fill) -> str | None` — for events booked outside normal execution (option assignment, exercise, expiry), whose ids differ on both feeds. Read "Book trades" in `services/relays/CLAUDE.md` first: the key holds the account id and must never be logged.

**Leave every other field of `BrokerRelay` alone.** The registry sets the owner, the delivery recording, the paused notifiers, the retry settings and the outage threshold after the adapter returns. An adapter never decides whose relay it is.

`connect` raises `relay_core.FatalListenerError` when reconnecting cannot help (e.g. a key without WebSocket permission): the listener stops and the operator is alerted at once.

## 4. Environment variables — follow the prefix convention

- Use `{RELAY}_` prefix for all relay-specific vars (e.g. `KRAKEN_API_KEY`).
- Use `relay_core.env.get_env()` / `get_env_int()` for vars that support prefix fallback.
- Use direct `os.environ.get()` wrapped in getter functions for broker-specific vars with no generic equivalent.
- Add the vars to `env_examples/env.relays` — **mandatory**. Follow the existing relay sections as a model.
- Update the `RELAYS` comment in `env_examples/env` to include the new relay name.

## 5. Register the module

Nothing to do: `services/relays/` is covered as a whole directory in `pyproject.toml` (pytest, ruff), the Makefile (`lint`, `typecheck`), `.dockerignore`, the relays image and the mounts of the local and E2E stacks. The registry imports `relays.<name>` by its name. Check that `make test` lists the new tests.

## 6. Timestamp normalisation

Every `Fill.timestamp` must be `YYYY-MM-DDTHH:MM:SS` (UTC, no `Z`, no fractional seconds). If the broker's native timestamp format is not ISO-8601, add `services/relays/<name>/timestamps.py` with a small `<format>_to_iso(raw) -> str` helper using `strptime` to validate strictly. The parser chains it as `normalize_timestamp(<format>_to_iso(raw), assume_tz=tz)`. **Never add broker format knowledge to `services/shared/time_format.py`** — keep it broker-agnostic.

## 7. Option contracts

If the broker supports options, populate `Fill.option` (`OptionContract`) when `assetClass == "option"`:

- `rootSymbol: str` — underlying ticker
- `strike: float`
- `expiryDate: str` — ISO `YYYY-MM-DD`. Use `flex_date_to_iso()` (or broker equivalent)
- `type: Literal["call", "put"]`

**Never emit a fill with `assetClass == "option"` when option metadata is missing or invalid** — skip the row and surface a parse error instead.

## 8. Write tests and the sample trade

Colocate unit tests next to source: `test_<name>.py`. If you added `timestamps.py`, add `test_timestamps.py` with positive + negative cases — the helper's job is to reject typos that `datetime.fromisoformat` would silently accept.

Cover the fetch failure contract: each expected failure (HTTP error, broker API error, malformed response) raises `FetchError` whose message names the broker's error, configuration rejections raise `FetchConfigError` while transient errors do not, and an unexpected exception propagates with its own type. If the fetch URL carries a credential, assert it is absent from the message. If you added a `health_check`, test each outcome against a real local server (`aiohttp.test_utils.TestServer`): healthy → `None`; broker-side down, HTTP error, and malformed body → a reason. See `TestBridgeHealthCheck` in `relays/ibkr/test_ibkr.py`.

**Sell side.** For every feed, test a sell and assert `volume < 0` and `cost > 0`. A buy-only test passes under either sign convention (see `services/relays/CLAUDE.md`).

**Sample trade.** The web console previews users' code on invented trades, so that they can write code for a broker's `raw` before they have traded there. Add one for the new broker:

1. In `services/relay_core/console/sandbox_code/sample_trades.py`, a `SampleTrade` whose `raw` is exactly what the adapter gives. Every id, account, company and amount is made up; the account is `UXXXXXXX`.
2. Its name in `SampleTradeName` (`services/relay_core/console/models.py`), then `make types`. Update the tests that list the names (`git grep -n stock_sell`) and the list of samples in the README.
3. `services/relays/<name>/test_sample_trades.py`: feed the `raw` of the sample to the adapter's real parser, aggregate, and compare with the sample. Without this test a sample can differ from real trades, and users' code then works in the preview and fails on a delivery. See `relays/kraken/test_sample_trades.py`, and `relays/ibkr/test_sample_trades.py` for two feeds and a trade with several fills.

`raw` reaches users (webhook payload, latest trade, preview): never put a credential in it.

## 9. Understand the listener/poller dedup interaction

When both `LISTENER_ENABLED` and `POLLER_ENABLED` are true for the same relay, two reconciliation layers run:

- **exec_id dedup** (always on): listener writes `execId` to the shared dedup DB; poller skips known `execId`s. Works when broker uses the **same identifier** on WS and REST (IBKR).
- **order-level dedup** (always on, listener-side write): listener stores `orderId` + `execId`. Poller drops candidates whose `orderId` was processed by the listener within `2 × POLL_INTERVAL`. Catches brokers where REST and WS identifiers differ (Kraken multi-match).

Verify experimentally whether the broker reuses identifiers across paths. If it does not, the order-level dedup will suppress the poller's fee-bearing webhook — document the fee trade-off.

## 10. Update the documentation

README: add the relay's env vars, webhook payload examples, broker-specific setup. If the listener does not reliably include fees, document the listener vs poller trade-off explicitly (see the Kraken section as a template). Also the places that list the supported brokers or their `source` values.

- `services/relays/<name>/CLAUDE.md` for the broker's own rules, with its mirror `.github/instructions/relays-<name>.instructions.md` (`applyTo: "services/relays/<name>/**"`). Add both to the table in the root `CLAUDE.md` and to `docs/INSTRUCTION_FILES.md`.
- `CONTRIBUTING.md` and `docs/ARCHITECTURE.md`: the diagram and the file trees that name the adapters.

## 11. Verify

`make test`, `make typecheck`, `make lint` and the E2E suite must all pass before deploying. Then try it on the local stack: `FAKE_FILL_RELAYS=<name>` with `make fake-fill RELAY=<name>` needs no broker account.

## Cross-cutting conventions to read first

- **Sign convention** — see `services/relays/CLAUDE.md`: forward the broker's own `volume` and `cost`, never sign them.
- **Fee normalisation** — see `services/relays/CLAUDE.md`: prefer `*_usd_equiv`, single-asset only, `abs()` per entry.
- **Timestamp normalisation** — same file: two-layer split (relay-owned `<format>_to_iso` + shared `normalize_timestamp`).
