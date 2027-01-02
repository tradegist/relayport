# RelayPort

A **relay between broker accounts** that provides clear, common interfaces to communicate with different brokers through a single interface layer — deployed to a DigitalOcean droplet with a single `make deploy`.

> [!WARNING]
> This project is under active development and not yet ready for prime time. You're welcome to use it, but expect frequent breaking changes.

## Why This Project?

Broker APIs are fragmented — each has its own data formats, auth patterns, and delivery mechanisms. Every integration rebuilds the same plumbing: polling, parsing, dedup, webhook delivery.

RelayPort abstracts this with a **relay adapter pattern**: one generic engine handles polling, dedup, aggregation, and webhook delivery; broker-specific adapters handle the API quirks. Adding a broker is writing one adapter.

Currently supports **IBKR** (Interactive Brokers) via the Flex Web Service and **Kraken** (crypto exchange) via REST + WebSocket v2. Deploys to a DigitalOcean droplet from **$4/month**, with:

- **A relay engine** that checks for trade fills and sends them to your webhook URL via a common payload format
- **Automatic HTTPS** via Caddy + Let's Encrypt
- **SQLite dedup** so each fill is delivered once under normal operation (at-least-once overall — see [Delivery semantics](#delivery-semantics))
- **A debug webhook inbox** for testing without hitting production services
- **Multi-account support** within each broker adapter
- **Optional real-time listeners** — IBKR via [ibkr_bridge](https://github.com/tradegist/ibkr_bridge) WebSocket, Kraken via native WS v2 executions channel

**Scope:** Broker → User (trade fill events). Future plans include User → Broker (order placement).

> **For IBKR order placement**, see the companion project [ibkr_bridge](https://github.com/tradegist/ibkr_bridge) — it runs the IB Gateway and exposes an HTTP API + WebSocket event stream.

## Table of Contents

- [Quick Start](#quick-start)
- [API Endpoints](#api-endpoints)
- [Market Data API](#market-data-api)
- [Architecture](#architecture)
- [Configuration](#configuration)
- [Webhook Payload](#webhook-payload)
  - [Option contracts](#option-contracts)
  - [Handling Webhooks in Your Consumer](#handling-webhooks-in-your-consumer)
  - [FX Rate Enrichment](#fx-rate-enrichment)
  - [Debug Webhook Inbox](#debug-webhook-inbox)
  - [Operational Alerts](#operational-alerts)
- [Web Console](#web-console)
- [IBKR Setup](#ibkr-setup)
- [Kraken Setup](#kraken-setup)
- [On-Demand Poll](#on-demand-poll)
- [Watermark Management](#watermark-management)
- [Pause & Resume](#pause--resume)
- [Security](#security)
- [Current Status](#current-status)
- [Contributing](#contributing)

## Quick Start

A fully-fledged IBKR relay server on DigitalOcean in under 2 minutes:

```
git clone  →  make setup  →  set env vars  →  make deploy  →  trade fills hit your webhook
```

### Prerequisites

- [Docker Desktop](https://docs.docker.com/desktop/) (includes Docker Compose v2)
- [Terraform](https://developer.hashicorp.com/terraform/install)
- A [DigitalOcean API token](https://cloud.digitalocean.com/account/api/tokens)
- [Node.js](https://nodejs.org) 20.19+ or 22.12+ (with `npm`) — the pre-deploy checks and the [Web Console](#web-console) bundle are built on your machine, never on the droplet
- An IBKR account with Flex Web Service enabled (see [IBKR Setup](#ibkr-setup))

**macOS / Linux** — install Docker Desktop and Terraform in one line:

```bash
# macOS (Homebrew)
brew install --cask docker && brew install terraform

# Linux (apt) — see links above for other distros
sudo apt-get install docker-compose-plugin && sudo apt-get install terraform
```

> **Windows** — install [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/) and [Terraform](https://developer.hashicorp.com/terraform/install) manually or via `winget install Docker.DockerDesktop Hashicorp.Terraform`.

### Steps

```bash
# 1. Clone and set up
git clone https://github.com/tradegist/relayport.git
cd relayport
make setup                    # Create .venv, install deps, copy env templates

# 2. Configure (3 files)
#    .env          → RELAYS=ibkr, NOTIFIERS=webhook, TARGET_WEBHOOK_URL, WEBHOOK_SECRET
#    .env.droplet  → DEPLOY_MODE=standalone, DO_API_TOKEN
#    .env.relays   → IBKR_FLEX_TOKEN, IBKR_FLEX_QUERY_ID

# 3. Deploy — provisions a droplet, starts all containers
make deploy

# That's it. Trade fills now arrive at your webhook URL.
# DNS and HTTPS can be configured later — the relay polls and delivers
# webhooks immediately, no inbound access needed.

# Tear down when done
make destroy
```

## API Endpoints

All endpoints require `Authorization: Bearer <API_TOKEN>` header (except health). The optional [Web Console](#web-console) API has its own session login.

### Trigger a poll

```
POST /relays/{relay_id}/poll/{poll_idx}
```

No body required. Immediately polls the broker for new fills and sends them to the configured webhook. `relay_id` is the relay's id: for a relay listed in `RELAYS` that is its name (`ibkr`, `kraken`). `poll_idx` is 1-based (e.g. `/relays/ibkr/poll/1` for the primary poller, `/relays/ibkr/poll/2` for the second account).

### Health check

```
GET /health
```

Returns `{"status": "ok"}`. No auth required.

## Market Data API

A separate service (`market_data`, port 8001) provides market data lookups. All `/v1/market-data/*` endpoints require `Authorization: Bearer <MD_API_TOKEN>` (a separate token from the relay `API_TOKEN`). The `/health` endpoint is unauthenticated.

### Upcoming dividend

```
GET /v1/market-data/dividends/upcoming?symbol=AAPL&target=yahoo
```

Returns the next upcoming dividend for one or more comma-separated symbols. `target` selects the data provider — currently only `yahoo` is supported.

**Query parameters:**

| Parameter | Required | Description                                         |
| --------- | -------- | --------------------------------------------------- |
| `symbol`  | Yes      | Comma-separated ticker(s), case-insensitive         |
| `target`  | Yes      | Data provider — currently only `yahoo` is supported |

**Example — single symbol:**

```bash
curl -H "Authorization: Bearer <MD_API_TOKEN>" \
  "https://trade.example.com/v1/market-data/dividends/upcoming?symbol=AAPL&target=yahoo"
```

```json
{
  "data": {
    "AAPL": {
      "ex_div_date": "2026-08-10",
      "payment_date": "2026-08-31",
      "dps": 0.27,
      "annual_dps": 1.08,
      "are_dates_estimated": true
    }
  },
  "errors": {}
}
```

**Example — multiple symbols:**

```bash
curl -H "Authorization: Bearer <MD_API_TOKEN>" \
  "https://trade.example.com/v1/market-data/dividends/upcoming?symbol=AAPL,MSFT,GOOG&target=yahoo"
```

```json
{
  "data": {
    "AAPL": {
      "ex_div_date": "2026-08-10",
      "payment_date": "2026-08-31",
      "dps": 0.27,
      "annual_dps": 1.08,
      "are_dates_estimated": true
    },
    "MSFT": {
      "ex_div_date": "2026-05-21",
      "payment_date": "2026-06-11",
      "dps": 0.91,
      "annual_dps": 3.64,
      "are_dates_estimated": false
    },
    "GOOG": {
      "ex_div_date": "2026-06-08",
      "payment_date": "2026-06-15",
      "dps": 0.22,
      "annual_dps": 0.88,
      "are_dates_estimated": false
    }
  },
  "errors": {}
}
```

**Response fields:**

| Field                                | Type             | Description                                                                                                           |
| ------------------------------------ | ---------------- | --------------------------------------------------------------------------------------------------------------------- |
| `data`                               | `object`         | Map of ticker → dividend info. Keys are uppercased tickers                                                            |
| `data[<TICKER>].ex_div_date`         | `string \| null` | Next ex-dividend date in `YYYY-MM-DD` format                                                                          |
| `data[<TICKER>].payment_date`        | `string \| null` | Next payment date in `YYYY-MM-DD` format                                                                              |
| `data[<TICKER>].dps`                 | `number \| null` | Dividend per share for this payment (per-payment amount, e.g. quarterly). `null` when unavailable                     |
| `data[<TICKER>].annual_dps`          | `number \| null` | Annualised dividend per share (from Yahoo's `dividendRate`). Divide `annual_dps` by `dps` to derive payment frequency |
| `data[<TICKER>].are_dates_estimated` | `boolean`        | `true` when Yahoo has not yet announced the next dates — they are estimated from historical rhythm                    |
| `errors`                             | `object`         | Map of ticker → `{code, message}` for any failed lookups. Successful tickers are not present here                     |
| `errors[<TICKER>].code`              | `string`         | Machine-readable error code (see [Error codes](#error-codes) below)                                                   |
| `errors[<TICKER>].message`           | `string`         | Human-readable detail about the failure                                                                               |

Fetch failures for individual tickers are isolated — they appear in `errors` without affecting the rest of `data`. When the request is handled successfully, these per-ticker lookup failures are returned in a `200` response; however, request-level or server-side faults may still return non-`200` HTTP responses (for example `401`, `422`, or `500`).

**Example — partial failure:**

```json
{
  "data": {
    "AAPL": {
      "ex_div_date": "2026-08-10",
      "payment_date": "2026-08-31",
      "dps": 0.27,
      "annual_dps": 1.08,
      "are_dates_estimated": true
    }
  },
  "errors": {
    "BADTICKER": {
      "code": "YAHOO_ERROR",
      "message": "Yahoo Finance quoteSummary HTTP 404 for BADTICKER"
    }
  }
}
```

### Health check (market data)

```
GET /v1/market-data/health
```

Returns `{"status": "ok"}`. No auth required. This is the public path routed through Caddy. The bare `/health` path is also available for Docker's internal health check (direct container port only).

### Error responses

HTTP-level errors (auth failures, validation errors, server faults) return a JSON body with a single `error` field in the format `"{message} [{CODE}]"`:

```json
{ "error": "Internal server error [INTERNAL_ERROR]" }
```

Yahoo Finance failures for individual tickers are **not** surfaced here — they appear in the per-ticker `errors` map with HTTP 200 (see above).

All non-200 responses — including routing errors (404, 405) — follow this format. For application errors the code is a string (e.g. `INTERNAL_ERROR`); for routing errors it is the numeric HTTP status (e.g. `404`).

**HTTP status codes:**

| Status | Code               | When                                                     |
| ------ | ------------------ | -------------------------------------------------------- |
| 401    | `UNAUTHORIZED`     | Missing or invalid `Authorization` header                |
| 422    | `VALIDATION_ERROR` | Missing or invalid query parameters (`symbol`, `target`) |
| 500    | `INTERNAL_ERROR`   | Server misconfiguration (e.g. `MD_API_TOKEN` not set)    |

### Error codes

The `code` field in per-ticker errors (and in HTTP-level error strings) is always one of the following:

Codes that appear in the per-ticker `errors` map (HTTP 200 response):

| Code                 | Meaning                                                                    |
| -------------------- | -------------------------------------------------------------------------- |
| `YAHOO_UNAUTHORIZED` | Yahoo session expired and could not be refreshed — transient, retry later  |
| `YAHOO_ERROR`        | Unexpected HTTP error from Yahoo Finance (e.g. 429, 404)                   |
| `FETCH_FAILED`       | Unexpected exception during the fetch (network timeout, parse error, etc.) |

Codes that appear as HTTP-level errors (non-200 response):

| Code               | HTTP status | Meaning                                             |
| ------------------ | ----------- | --------------------------------------------------- |
| `UNAUTHORIZED`     | 401         | Missing or invalid `Authorization` header           |
| `VALIDATION_ERROR` | 422         | Missing or invalid query parameters                 |
| `INTERNAL_ERROR`   | 500         | Server misconfiguration — not caused by the request |

## Architecture

```
┌────────────────────────────────────────────────────────────────┐
│  DigitalOcean Droplet                                          │
│                                                                │
│  ┌────────────────────────────────────────────────────────┐    │
│  │  caddy (reverse proxy + auto HTTPS)                    │    │
│  │  trade.example.com → relays:8000                       │    │
│  │  trade.example.com → market_data:8001                  │    │
│  │  Ports: 80 (HTTP→redirect), 443 (HTTPS)                │    │
│  └──────────┬──────────────────┬──────────────┬───────────┘    │
│             │                  │              │                │
│  ┌──────────▼───────┐  ┌───────▼───────┐  ┌──▼─────────────┐  │
│  │  relays          │  │  market_data  │  │  debug         │  │
│  │  Registry        │  │  Yahoo client │  │  (optional)    │  │
│  │  Poller engine   │  │  Dividend API │  │  Webhook inbox │  │
│  │  Listener engine │  │  Bearer auth  │  │  POST/GET/DEL  │  │
│  │  HTTP API        │  └───────────────┘  └────────────────┘  │
│  │  SQLite dedup    │                                          │
│  └──────────────────┘                                          │
│                                                                │
│  Firewall: SSH from deployer IP only                           │
│  HTTP/HTTPS open (Caddy auto-redirects HTTP → HTTPS)           │
└────────────────────────────────────────────────────────────────┘
```

Up to six containers (debug, console and user code sandbox are optional), all but the last in a single Docker network:

- **`caddy`** — [Caddy 2](https://caddyserver.com/) reverse proxy with automatic HTTPS via Let's Encrypt. Routes `/relays/*` to the relays service and `/v1/market-data/*` to market_data.
- **`relays`** — Multi-relay service that loads broker adapters via the registry pattern. Runs pollers (periodic Flex fetch), an optional real-time WebSocket listener, and an HTTP API. Each broker adapter is a plugin that provides fetch/parse callbacks — the generic engines handle dedup, aggregation, notification, and scheduling. **Does not hold any broker sessions** — trade normally via web/mobile.
- **`market_data`** — Market data lookup service. Exposes a REST API for dividend information via Yahoo Finance. Protected by its own Bearer token (`MD_API_TOKEN`), separate from the relay API token.
- **`debug`** — Optional debug webhook inbox. Captures webhook payloads for inspection during development. Enabled when `DEBUG_WEBHOOK_PATH` is set.
- **`console`** — Optional [Web Console](#web-console) UI: a static bundle behind a file server, at `/console/`. Its API is served by `relays`. Runs only when `WEB_CONSOLE_ENABLED=true`.
- **`user_code_sandbox`** — Optional. Runs the JavaScript that users write for the columns of a [Google Sheet notifier](#google-sheet-notifiers). That code is not trusted, so the container has no network, no secrets, a read-only file system and small limits on memory, CPU and processes; `relays` reaches it through a Unix socket. Runs only when the web console is on and `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` are both set. After removing them, the container stays until `docker compose rm -sf user_code_sandbox` on the droplet.

> **Delivery semantics.** <a name="delivery-semantics"></a> Delivery is **at-least-once**, never at-most-once. A fill is marked processed only _after_ the webhook succeeds (mark-after-notify) — the deliberate trade-off is that a genuinely failed delivery is retried rather than silently lost, so any failure the relay cannot distinguish from non-delivery produces a duplicate instead. The common trigger is a slow receiver: if your endpoint accepts the request but has not answered 40 seconds after the relay began (10 of them to open the connection), the relay counts the attempt as failed and re-sends — each retry and each next-cycle re-send is a duplicate on your side. The 40 seconds cover the whole exchange, not each part of the answer. The relay needs only the status: it reads the body of an answer when the status is an error, and then its first 64 KB, as they come (it asks for an answer that is not compressed, and decompresses none). **Design your webhook consumer to be idempotent**: deduplicate on the `deliveryId` field / `X-Delivery-Id` header — identical across retries and re-sends of the same trades. Full checklist with code examples: [Handling Webhooks in Your Consumer](#handling-webhooks-in-your-consumer).

## Domains & HTTPS

> **Not required to get started.** The relay's core job is entirely outbound — poll the broker, send webhooks. It works immediately after `make deploy` without DNS or HTTPS. A domain is only needed for inbound access: on-demand polls via the API, health checks, and the debug webhook inbox.

Set `SITE_DOMAIN` and `API_TOKEN` in `.env` when you're ready for inbound access. Caddy uses the domain to automatically provision a TLS certificate from Let's Encrypt.

### Setup

1. Point the domain to the droplet's reserved IP as an **A record**:
   ```
   trade.example.com  A  1.2.3.4
   ```
2. Set it in `.env`:
   ```
   SITE_DOMAIN=trade.example.com
   ```
3. Start the stack — Caddy will automatically obtain and renew the certificate.

Caddy answers with `Strict-Transport-Security: max-age=31536000` for this host (not for its subdomains): after a first visit, a browser refuses plain HTTP for it for a year. It also removes the `Server` header of the services' answers. In shared mode the host project's Caddy answers instead, so add the two `header` lines of `infra/caddy/Caddyfile` to its site block by hand.

> **Can I use just an IP address?** No. Let's Encrypt does not issue certificates for bare IP addresses.

## Droplet Sizing

Set `DROPLET_SIZE` in `.env.droplet` to control the droplet size. The relay is lightweight — the smallest droplet ($4/month) works fine:

```env
DROPLET_SIZE=s-1vcpu-512mb   # $4/month (default)
```

This size needs swap: the relay image is built on the droplet and compiles SQLite, which takes about 350 MB of memory, and the web console needs swap to run. In standalone mode, a new droplet gets a 2 GB swap file when `make deploy` creates it. On a shared droplet, or one created before RelayPort added that file, check that there is one (`swapon --show`).

## Configuration

Configuration is split across three environment files, plus a fourth that replaces them on the local stack ([`.env.local`](#envlocal--local-stack-never-pushed)). Templates are in `env_examples/` — `make setup` copies them to `.<name>` if missing.

### `.env` — App config

| Variable                            | Required | Default                 | Description                                                                                                                                                                                                                                                     |
| ----------------------------------- | -------- | ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SITE_DOMAIN`                       | Yes      | —                       | Domain for the relay API (see [Domains & HTTPS](#domains--https))                                                                                                                                                                                               |
| `API_TOKEN`                         | Yes      | —                       | Bearer token for `/relays/*` endpoints (`openssl rand -hex 32`). A deploy refuses one under 32 characters                                                                                                                                                       |
| `MD_API_TOKEN`                      | Yes      | —                       | Bearer token for `/v1/market-data/*` endpoints (separate from `API_TOKEN`, `openssl rand -hex 32`). A deploy refuses one under 32 characters                                                                                                                    |
| `RELAYS`                            | No       | —                       | Comma-separated relay adapters (e.g. `ibkr`, `ibkr,kraken`). Empty = API server only                                                                                                                                                                            |
| `NOTIFIERS`                         | No       | —                       | Active notification backends (e.g. `webhook`). Empty = dry-run                                                                                                                                                                                                  |
| `TARGET_WEBHOOK_URL`                | No       | —                       | Webhook endpoint (empty = log-only dry-run)                                                                                                                                                                                                                     |
| `WEBHOOK_SECRET`                    | No       | —                       | HMAC-SHA256 key for signing payloads (required if NOTIFIERS=webhook)                                                                                                                                                                                            |
| `POLL_INTERVAL`                     | No       | `600`                   | Flex poll interval (seconds). **IBKR limit: 10 req/minute per token (shared across query IDs) — do not set below 420 (7 min)**                                                                                                                                  |
| `POLLER_ENABLED`                    | No       | `true`                  | Set to `false` to disable the poller globally (relay override: `{RELAY}_POLLER_ENABLED`)                                                                                                                                                                        |
| `LISTENER_ENABLED`                  | No       | —                       | Set to `true` to enable real-time WS listeners globally; IBKR requires `ibkr_bridge`, Kraken does not                                                                                                                                                           |
| `LISTENER_DEBOUNCE_MS`              | No       | `0`                     | Milliseconds to buffer fills before flushing                                                                                                                                                                                                                    |
| `LISTENER_MAX_FILL_AGE_HOURS`       | No       | `24`                    | Listener drops (logs + alerts) fills executed longer ago than this instead of sending them — guards against WS replays. Relay override: `{RELAY}_LISTENER_MAX_FILL_AGE_HOURS`                                                                                   |
| `LISTENER_RETRY_DELAYS_S`           | No       | `60,300,900`            | Seconds before each listener retry of a send that failed with 5xx / timeout. A 4xx or exhausted retries drop the fills + alert. Relay override: `{RELAY}_LISTENER_RETRY_DELAYS_S`                                                                               |
| `DEDUP_RETENTION_DAYS`              | No       | `90`                    | Days processed-fill dedup rows are kept (pruned at startup). A fill replayed after its row is pruned looks new                                                                                                                                                  |
| `IBKR_LISTENER_EXEC_EVENTS_ENABLED` | No       | `false`                 | Enable `execDetailsEvent` webhooks (2x volume, lower latency)                                                                                                                                                                                                   |
| `DEBUG_WEBHOOK_PATH`                | No       | —                       | Send every notifier to the debug inbox instead of its own destination (see [Debug Webhook Inbox](#debug-webhook-inbox)). It is the inbox's only protection: a deploy refuses one under 32 characters                                                            |
| `MAX_DEBUG_WEBHOOK_PAYLOADS`        | No       | `100`                   | Max payloads stored in the debug inbox (hard max: 150, FIFO eviction)                                                                                                                                                                                           |
| `FAKE_FILL_RELAYS`                  | No       | —                       | Development only. Relays loaded without their broker adapter, fed by `make fake-fill` (see [Trying notifiers with fake fills](#trying-notifiers-with-fake-fills)). Outside the local stack it requires `DEBUG_WEBHOOK_PATH`; a relay cannot also be in `RELAYS` |
| `DEBUG_LOG_LEVEL`                   | No       | `INFO`                  | Set to `DEBUG` to include full payload+headers in `docker logs debug`                                                                                                                                                                                           |
| `FX_RATES_ENABLED`                  | No       | `false`                 | Attach `fxRate`/`fxRateBase`/`fxRateSource` to each Trade (see [FX Rate Enrichment](#fx-rate-enrichment))                                                                                                                                                       |
| `FX_RATES_BASE_CURRENCY`            | No\*     | —                       | ISO-4217 base currency (required when `FX_RATES_ENABLED=true`)                                                                                                                                                                                                  |
| `FX_RATE_API_KEY`                   | No       | —                       | [exchangerate-api.com](https://www.exchangerate-api.com) key — enables historical rates                                                                                                                                                                         |
| `FX_CACHE_RETENTION_DAYS`           | No       | `730`                   | Days to retain cached historical rates in the meta DB                                                                                                                                                                                                           |
| `RESEND_API_KEY`                    | No\*     | —                       | Resend API key — enables [Operational Alerts](#operational-alerts) when set with `ALERT_REPORT_EMAIL_TO`                                                                                                                                                        |
| `ALERT_REPORT_EMAIL_TO`             | No\*     | —                       | Recipient email for operational alerts (required to enable alerts)                                                                                                                                                                                              |
| `ALERT_EMAIL_FROM`                  | No       | `onboarding@resend.dev` | Optional sender address (must be verified in Resend for production use)                                                                                                                                                                                         |
| `ALERT_COOLDOWN_MINUTES`            | No       | `60`                    | Suppress duplicate alerts with the same key within this window (also the reminder cadence of outage alerts)                                                                                                                                                     |
| `OUTAGE_ALERT_MINUTES`              | No       | `15`                    | Email when a poller or listener keeps failing this long (see [Outage alerts](#operational-alerts)). `0` disables. Relay override: `{RELAY}_OUTAGE_ALERT_MINUTES`                                                                                                |
| `WEB_CONSOLE_ENABLED`               | No       | `false`                 | Turn on the [Web Console](#web-console): notifiers are managed in a web UI at `/console/` and kept in the console db instead of env vars. Needs an [encryption key](#encryption-of-stored-secrets) (`make encryption-key`)                                      |
| `CONSOLE_USER`                      | No       | `admin`                 | Web console admin's user name. No `@`, no spaces; not case-sensitive                                                                                                                                                                                            |
| `CONSOLE_PASSWORD`                  | No\*     | —                       | Web console admin's password, 15 to 256 characters (required when `WEB_CONSOLE_ENABLED=true`). Only a hash of it is stored                                                                                                                                      |
| `CONSOLE_SESSION_HOURS`             | No       | `24`                    | Hours a web console login stays valid (1–720)                                                                                                                                                                                                                   |
| `CONSOLE_PUBLIC_URL`                | No\*     | —                       | The address the web console is opened at, such as `https://trade.example.com`: scheme and host, no path. Required when a [Google client](#google-accounts) is set, not read otherwise. `https` only (except for `localhost`), and a domain name                 |
| `DELIVERY_RETRY_DELAYS_S`           | No       | `60,300,900,3600,21600` | Web console only. Seconds to wait before each retry of a delivery that reached some notifiers but not this one (see [Delivery records and retries](#delivery-records-and-retries)); up to 20 entries, `none` disables these retries                             |
| `DELIVERY_RETENTION_DAYS`           | No       | `30`                    | Web console only. Days a delivery record is kept                                                                                                                                                                                                                |

### `.env.droplet` — CLI-only (never pushed to containers)

| Variable       | Required | Default            | Description                                                                  |
| -------------- | -------- | ------------------ | ---------------------------------------------------------------------------- |
| `DEPLOY_MODE`  | Yes      | —                  | `standalone` (own droplet via Terraform) or `shared` (existing droplet)      |
| `DO_API_TOKEN` | Yes\*    | —                  | DigitalOcean API token (standalone only — can be removed after first deploy) |
| `DROPLET_IP`   | Yes\*    | —                  | Droplet IP (from Terraform output in standalone; provided by host in shared) |
| `SSH_KEY`      | No       | `~/.ssh/relayport` | SSH key path — **shared mode only**. Standalone auto-generates.              |
| `DROPLET_SIZE` | No       | `s-1vcpu-512mb`    | Override droplet size slug                                                   |

### `.env.local` — Local stack (never pushed)

The only file the local stack reads (`make dev`, `make local-up`, `make sync ENV=local`), and the only one the CLI's local commands read (`make poll ENV=local`, …). Nothing in `.env`, `.env.relays` or `.env.droplet` reaches the local stack, so a production webhook, token or broker account is used there only if you copy it into this file. `make sync` and `make deploy` never push it. It can hold any variable of `.env` and `.env.relays`.

`make dev`, `make local-up` and `make setup` create it when it is missing. When it lacks a variable the local stack cannot start without, the command stops, names it and prints the line to add.

The template (`env_examples/env.local`) sets:

| Variable                                               | Template value           | Why                                                                                                                                      |
| ------------------------------------------------------ | ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `API_TOKEN`                                            | `local-api-token`        | Required. Token of the local `/relays/*` endpoints                                                                                       |
| `MD_API_TOKEN`                                         | `local-md-api-token`     | Required. Token of the local `/v1/market-data/*` endpoints                                                                               |
| `SITE_DOMAIN`                                          | `unused`                 | Required by `docker-compose.yml`, not used locally                                                                                       |
| `WEB_CONSOLE_ENABLED`                                  | `true`                   | Web console on locally. It starts with no notifier                                                                                       |
| `CONSOLE_PASSWORD`                                     | `local-console-password` | Local login password, for the user name `admin`. The local ports listen on `127.0.0.1` only, so it is not reachable from your network    |
| `CONSOLE_PUBLIC_URL`                                   | `http://localhost:5173`  | Where `make dev` serves the console. Google sends people back there                                                                      |
| `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | not set                  | No Google sign-in locally. Set a client made for development to try it                                                                   |
| `RELAYS`                                               | empty                    | No relay is loaded: no broker account is polled, no listener connects. To connect one, name it and copy its variables from `.env.relays` |
| `DEBUG_WEBHOOK_PATH`                                   | not set                  | Notifiers send to their real destinations. Set it (`local-dev`) to send everything to the local debug inbox instead                      |
| `FAKE_FILL_RELAYS`                                     | `ibkr`                   | Loads the relay without its broker adapter, so `make fake-fill` has a relay to send through                                              |
| `DELIVERY_RETRY_DELAYS_S`                              | `30,60,120,300`          | Short retry delays: the first retry within a minute, the last about 9 minutes after the failure                                          |

A fresh local stack sends nothing outside your machine: no broker, no notifier and no alert email is set up. The notifiers you add send to their real destinations. When you connect a real relay, set `DEBUG_WEBHOOK_PATH` as well, unless its real trades should reach those destinations too. Remove `FAKE_FILL_RELAYS` when the relays you connect include the one it names: a relay cannot be in both, and the `relays` container otherwise exits at startup.

The local stack keeps its data (console notifiers and sessions, dedup, watermarks, audit log) in Docker volumes, which survive `make local-down` and Ctrl-C in `make dev`. Add notifiers in the console: it imports those defined in env vars on its first boot only.

### `.env.relays` — Relay-prefixed vars

| Variable                       | Required | Description                                                                                                                                                                                                                                                                                                                                                                                                        |
| ------------------------------ | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `IBKR_FLEX_TOKEN`              | Yes      | Flex Web Service token (from Client Portal)                                                                                                                                                                                                                                                                                                                                                                        |
| `IBKR_FLEX_QUERY_ID`           | Yes      | Flex Query ID (Trade Confirmation or Activity)                                                                                                                                                                                                                                                                                                                                                                     |
| `IBKR_ACCOUNT_TIMEZONE`        | Yes\*    | IANA timezone of IBKR Flex timestamps, which carry none. **Required when Flex polling is configured** (boot fails otherwise); IBKR does not document the zone — on the one account verified (US-listed instruments) it was US Eastern, `America/New_York`. See [Verifying `IBKR_ACCOUNT_TIMEZONE`](#verifying-ibkr_account_timezone). Bridge (listener) times carry their own UTC offset. Invalid value fails boot |
| `IBKR_FLEX_QUERY_ID_2`         | No       | Second account query ID (enables second poller within same relay)                                                                                                                                                                                                                                                                                                                                                  |
| `IBKR_FLEX_TOKEN_2`            | No       | Second account token (defaults to primary if omitted)                                                                                                                                                                                                                                                                                                                                                              |
| `IBKR_FLEX_LOOKBACK_DAYS`      | No       | Override saved query Period with "last N calendar days" via the `p` URL param (1-365). **Do not set** when using a Trade Confirmation query with a "Today" period — it overrides that period to a historical window, causing intraday fills to be missed. Only applicable for Activity Flex queries.                                                                                                               |
| `IBKR_NOTIFIERS`               | No       | Override `NOTIFIERS` for IBKR relay only                                                                                                                                                                                                                                                                                                                                                                           |
| `IBKR_TARGET_WEBHOOK_URL`      | No       | Override `TARGET_WEBHOOK_URL` for IBKR relay only                                                                                                                                                                                                                                                                                                                                                                  |
| `IBKR_WEBHOOK_SECRET`          | No       | Override `WEBHOOK_SECRET` for IBKR relay only                                                                                                                                                                                                                                                                                                                                                                      |
| `IBKR_POLL_INTERVAL`           | No       | Override `POLL_INTERVAL` for IBKR relay only. **Minimum recommended: 420 (7 min) — see rate-limit note in `POLL_INTERVAL`**                                                                                                                                                                                                                                                                                        |
| `IBKR_POLLER_ENABLED`          | No       | Override `POLLER_ENABLED` for IBKR relay only                                                                                                                                                                                                                                                                                                                                                                      |
| `IBKR_BRIDGE_HEALTH_URL`       | No       | ibkr_bridge health endpoint the listener probes every minute (see [IBKR real-time listener](#ibkr-real-time-listener)). Default: `/health` on the `IBKR_BRIDGE_WS_URL` host — set `https://trade.example.com/ibkr/health` when the bridge is reached through Caddy                                                                                                                                                 |
| **Kraken**                     |          |                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `KRAKEN_API_KEY`               | Yes\*    | Kraken API key (required when `kraken` is in `RELAYS`)                                                                                                                                                                                                                                                                                                                                                             |
| `KRAKEN_API_SECRET`            | Yes\*    | Kraken API secret, base64-encoded (required with API key)                                                                                                                                                                                                                                                                                                                                                          |
| `KRAKEN_LISTENER_ENABLED`      | No       | Enable WS v2 real-time listener (default: `false`)                                                                                                                                                                                                                                                                                                                                                                 |
| `KRAKEN_LISTENER_DEBOUNCE_MS`  | No       | Buffer fills N ms before dispatching webhook (default: `0`)                                                                                                                                                                                                                                                                                                                                                        |
| `KRAKEN_LOOKBACK_DAYS`         | No       | How far back each REST poll looks for trades, in days (default: `30`, min: `1`)                                                                                                                                                                                                                                                                                                                                    |
| `KRAKEN_POLL_INTERVAL`         | No       | Override `POLL_INTERVAL` for Kraken relay only                                                                                                                                                                                                                                                                                                                                                                     |
| `KRAKEN_POLLER_ENABLED`        | No       | Override `POLLER_ENABLED` for Kraken relay only                                                                                                                                                                                                                                                                                                                                                                    |
| `KRAKEN_NOTIFIERS`             | No       | Override `NOTIFIERS` for Kraken relay only                                                                                                                                                                                                                                                                                                                                                                         |
| `KRAKEN_TARGET_WEBHOOK_URL`    | No       | Override `TARGET_WEBHOOK_URL` for Kraken relay only                                                                                                                                                                                                                                                                                                                                                                |
| `KRAKEN_WEBHOOK_SECRET`        | No       | Override `WEBHOOK_SECRET` for Kraken relay only                                                                                                                                                                                                                                                                                                                                                                    |
| `KRAKEN_NOTIFY_RETRIES`        | No       | Override `NOTIFY_RETRIES` for Kraken relay only                                                                                                                                                                                                                                                                                                                                                                    |
| `KRAKEN_NOTIFY_RETRY_DELAY_MS` | No       | Override `NOTIFY_RETRY_DELAY_MS` for Kraken relay only                                                                                                                                                                                                                                                                                                                                                             |
| `GOOGLE_OAUTH_CLIENT_ID`       | No       | Web console only. Id of the OAuth client people connect their [Google account](#google-accounts) with. Set it with the secret, or neither: with only one the relay does not start. Needs `CONSOLE_PUBLIC_URL`. It also starts the `user_code_sandbox` container                                                                                                                                                    |
| `GOOGLE_OAUTH_CLIENT_SECRET`   | No       | Secret of the same client                                                                                                                                                                                                                                                                                                                                                                                          |

Adding a new relay's vars requires no compose changes — just add prefixed vars to `.env.relays`.

## Webhook Payload

When orders fill, the relay POSTs a JSON payload with all trades batched into a single request:

```json
{
  "broker": "ibkr",
  "relayId": "ibkr",
  "type": "trades",
  "deliveryId": "a3f8c91d2e074b56",
  "data": [
    {
      "orderId": "684196618",
      "symbol": "AAPL",
      "assetClass": "equity",
      "side": "buy",
      "orderType": "market",
      "price": 254.6,
      "volume": 1.0,
      "cost": -254.6,
      "fee": 1.0,
      "fillCount": 1,
      "execIds": ["0001f4e8.67890abc.01.01"],
      "timestamp": "2026-04-02T13:30:08",
      "source": "flex",
      "raw": {
        "accountId": "UXXXXXXX",
        "assetCategory": "STK",
        "currency": "USD",
        "commission": -1.0,
        "commissionCurrency": "USD",
        "tradeDate": "20260402",
        "dateTime": "20260402;093008",
        "orderTime": "20260401;183713",
        "orderType": "MKT",
        "listingExchange": "NASDAQ",
        "exchange": "IBDARK",
        "underlyingSymbol": "AAPL"
      }
    }
  ],
  "errors": []
}
```

The envelope uses a discriminated union pattern — `broker` identifies the broker and `type` identifies the event kind. Consumers should type their variables as `WebhookPayload` (the union). Currently the only variant is `WebhookPayloadTrades` (`type: "trades"`); new event types (e.g. orders, positions) will be added as new variants.

`relayId` is the id of the relay that sent the payload. A relay defined in the env file (`RELAYS=ibkr,kraken`) has its name as id, so there `relayId` equals `broker`. Do not parse it: treat it as an opaque string.

`deliveryId` is a **content-derived dedup key** (also sent as the `X-Delivery-Id` header): a hash of the broker plus each trade's `orderId` and `execIds`. It is deliberately independent of `relayId`, prices, volumes, and timestamps, so retry attempts and next-cycle re-sends of the same trades carry the **same** `deliveryId` — deduplicate on it to make your consumer idempotent (see [Delivery semantics](#delivery-semantics) and the [known gap](#a-known-gap-you-can-safely-ignore) for brokers whose real-time and polling paths report different execution identifiers).

### CommonFill Contract

All broker adapters use the same **CommonFill** model. The `data` array contains `Trade` objects with these guaranteed fields:

| Field          | Type                     | Description                                                                                                                                                            |
| -------------- | ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `orderId`      | `string`                 | Permanent order identifier (unique per account)                                                                                                                        |
| `symbol`       | `string`                 | Instrument symbol. For options, this is the OCC ticker with spaces removed for URL-friendliness (e.g. `AVGO260620C00200000`); the underlying is in `option.rootSymbol` |
| `assetClass`   | `AssetClass`             | `"equity"`, `"option"`, `"crypto"`, `"future"`, `"forex"`, or `"other"`                                                                                                |
| `side`         | `"buy" \| "sell"`        | Trade direction (lowercase)                                                                                                                                            |
| `orderType`    | `OrderType \| null`      | Normalized: `"market"`, `"limit"`, `"stop"`, `"stop_limit"`, `"trailing_stop"`, or `null`                                                                              |
| `price`        | `number`                 | VWAP when aggregated, single fill price otherwise. Always a positive magnitude — never signed (see [Sign convention](#sign-convention))                                |
| `volume`       | `number`                 | Sum of fill quantities, **signed**: positive on buy, negative on sell (see [Sign convention](#sign-convention))                                                        |
| `cost`         | `number`                 | Net cash delta (sum of fills), **signed**: negative on buy (money out), positive on sell (money in) (see [Sign convention](#sign-convention))                          |
| `fee`          | `number`                 | Total fees/commissions — always positive (amount paid), never signed                                                                                                   |
| `fillCount`    | `number`                 | Number of fills aggregated into this trade                                                                                                                             |
| `execIds`      | `string[]`               | One execution ID per fill (for tracing back to individual fills)                                                                                                       |
| `timestamp`    | `string`                 | Latest fill timestamp. Canonical form: `YYYY-MM-DDTHH:MM:SS`, always UTC, no `Z` suffix, no fractional seconds                                                         |
| `source`       | `string`                 | Origin: `"flex"` (IBKR Flex poll), `"execDetailsEvent"` / `"commissionReportEvent"` (IBKR WS), `"rest_poll"` (Kraken REST), `"ws_execution"` (Kraken WS)               |
| `currency`     | `string \| null`         | ISO-4217 currency of the asset traded (e.g. `"USD"` for AAPL). `null` when the broker doesn't expose it                                                                |
| `option`       | `OptionContract \| null` | Option contract metadata. Populated when `assetClass == "option"`, `null` for all other instruments. See [Option contracts](#option-contracts) below                   |
| `fxRate`       | `number \| null`         | FX rate such that `cost * fxRate = cost_in_base`. Only populated when `FX_RATES_ENABLED=true` (see [FX Rate Enrichment](#fx-rate-enrichment))                          |
| `fxRateBase`   | `string \| null`         | ISO-4217 base currency the `fxRate` converts to                                                                                                                        |
| `fxRateSource` | `string \| null`         | `"historical"` or `"latest"` — whether the rate is the trade-day rate (paid API) or most recent (keyless)                                                              |
| `raw`          | `object`                 | Original broker-specific payload (all fields, unmodified)                                                                                                              |

The `raw` object preserves the full broker-specific data. For IBKR Flex, this includes ~100 XML attributes (account info, security details, financial fields, dates). Consumers should treat `raw` as opaque broker data — the CommonFill fields above are the stable contract.

The `errors` array contains warnings about parse problems — it is empty when everything parsed cleanly.

### Sign convention

RelayPort **deliberately departs** from the FIX/exchange norm of "unsigned magnitude + separate side flag". `volume` and `cost` are _signed deltas_, so a consumer can fold a stream of trades into a position with a plain `SUM` — no `CASE WHEN side = 'sell'` anywhere.

| Field    | Meaning                      | Buy      | Sell     |
| -------- | ---------------------------- | -------- | -------- |
| `volume` | Position delta (units)       | positive | negative |
| `cost`   | Cash delta (currency)        | negative | positive |
| `fee`    | Amount paid (always a debit) | positive | positive |
| `price`  | Unit price (never signed)    | positive | positive |

`volume` and `cost` always carry **opposite** signs: buying adds units and spends cash; selling removes units and receives cash.

```sql
-- Net position per instrument
SELECT symbol, SUM(volume) AS units FROM trades GROUP BY symbol;

-- Net cash impact, fees included
SELECT SUM(cost) - SUM(fee) AS net_cash FROM trades;
```

`side` remains authoritative for direction and is always consistent with the sign — it is not redundant, since a zero-volume trade carries no sign.

**Two caveats.**

1. **`SUM(volume)` is net units transacted through RelayPort, not a custody-accurate holding.** Stock splits, transfers in/out, and option assignment or exercise all move a real position without ever producing a fill. Don't reconcile a broker statement against it.
2. **Never sum across asset classes.** An option's `volume` is denominated in _contracts_, and one contract covers `multiplier` (typically 100) shares. Group by `symbol` — OCC tickers keep option series distinct from their underlying.

Normalization happens once, at the model boundary in [`services/shared/models.py`](services/shared/models.py), never in the individual adapters. Brokers disagree wildly — IBKR Flex signs `quantity` the same way RelayPort does but reports `cost` as an inverted _cost-basis_ delta, while the IBKR bridge, Kraken REST, and Kraken WS all send unsigned magnitudes — and enforcing centrally means a new adapter cannot introduce yet another convention.

### Option contracts

When `assetClass == "option"`, the `option` object is populated (non-null) and contains:

| Field        | Type              | Description                              |
| ------------ | ----------------- | ---------------------------------------- |
| `rootSymbol` | `string`          | Underlying ticker (e.g. `"AVGO"`)        |
| `strike`     | `number`          | Strike price                             |
| `expiryDate` | `string`          | Expiry date in ISO format (`YYYY-MM-DD`) |
| `type`       | `"call" \| "put"` | Option type                              |

Example — IBKR option trade (AVGO call, sold via Flex):

```json
{
  "broker": "ibkr",
  "relayId": "ibkr",
  "type": "trades",
  "deliveryId": "9c4e12ab7d3f8016",
  "data": [
    {
      "orderId": "684196620",
      "symbol": "AVGO260620C00200000",
      "assetClass": "option",
      "side": "sell",
      "orderType": "limit",
      "price": 5.2,
      "volume": -1.0,
      "cost": 520.0,
      "fee": 0.65,
      "fillCount": 1,
      "execIds": ["0001f4e8.67890abc.02.01"],
      "timestamp": "2026-04-02T14:05:00",
      "source": "flex",
      "currency": "USD",
      "option": {
        "rootSymbol": "AVGO",
        "strike": 200.0,
        "expiryDate": "2026-06-20",
        "type": "call"
      },
      "raw": { "...": "..." }
    }
  ],
  "errors": []
}
```

Rows with `assetClass == "option"` where option metadata is missing or invalid are skipped and surfaced in the `errors` array rather than emitted with an incomplete `option` object. This means any trade that reaches your webhook with `assetClass == "option"` is guaranteed to have a non-null `option` field — the invariant is enforced by the parsers rather than by the type schema (which models `option` as `OptionContract | null` to cover non-option assets).

Each request carries two relay-set headers:

- **`X-Delivery-Id`** — the payload's `deliveryId`, exposed as a header so receivers can dedupe before parsing the body.
- **`X-Signature-256`** — HMAC-SHA256 of the body.

The payload is signed with HMAC-SHA256. Verify using the `X-Signature-256` header:

```python
# Python
import hashlib, hmac

expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
assert header_value == f"sha256={expected}"
```

```js
// Node.js
const crypto = require("crypto");

const expected = crypto.createHmac("sha256", secret).update(body).digest("hex");
assert(headerValue === `sha256=${expected}`);
```

If `TARGET_WEBHOOK_URL` is empty, the relay logs the payload to stdout (dry-run mode) instead of sending it.

### Handling Webhooks in Your Consumer

Process every incoming request in this order: **verify → dedupe → process → respond**. Verification comes first because the other steps trust the payload; respond within 30 seconds of the connection (acking only after processing is fine — see [Delivery semantics](#delivery-semantics)).

#### 1. Verify `X-Signature-256`

Compute the HMAC over the **raw request bytes**, before any JSON parsing — the relay serialises with `indent=2`, so re-serialising a parsed object (`JSON.stringify`) will not round-trip byte-identically and the signature will never match. Use a constant-time comparison, never `===`:

```ts
// TypeScript (Node)
import { createHmac, timingSafeEqual } from "node:crypto";

function verifySignature(
  rawBody: Buffer,
  header: string | undefined,
  secret: string,
): boolean {
  if (!header?.startsWith("sha256=")) return false;
  const expected = createHmac("sha256", secret).update(rawBody).digest();
  const received = Buffer.from(header.slice("sha256=".length), "hex");
  return (
    received.length === expected.length && timingSafeEqual(received, expected)
  );
}

// Express: keep the body raw until after verification
app.post("/webhook", express.raw({ type: "application/json" }), (req, res) => {
  if (
    !verifySignature(
      req.body,
      req.header("X-Signature-256"),
      process.env.WEBHOOK_SECRET!,
    )
  ) {
    return res.status(401).json({ error: "invalid signature" });
  }
  const payload = JSON.parse(req.body.toString("utf8"));
  // ... dedupe (step 2), then process
  return res.status(200).json({ ok: true });
});
```

#### 2. Deduplicate on `X-Delivery-Id`

Retries and next-cycle re-sends of the same trades carry the identical `X-Delivery-Id`, so a keyed lookup collapses them. In Pipedream, attach a [Data Store](https://pipedream.com/docs/data-stores) to a Node.js code step placed right after the HTTP trigger:

```js
// Pipedream code step — dedupe on X-Delivery-Id
export default defineComponent({
  props: {
    db: { type: "data_store" },
  },
  async run({ steps, $ }) {
    const deliveryId = steps.trigger.event.headers["x-delivery-id"];
    if (!deliveryId) return; // header absent (older relay version) — process normally

    const key = `delivery:${deliveryId}`;
    if (await this.db.has(key)) {
      // A duplicate is a success from the relay's perspective — ack it
      // BEFORE exiting. $.flow.exit() skips every remaining step,
      // including a trailing HTTP-response step; on a custom-response
      // trigger the relay would then receive an error, count the
      // delivery as failed, and re-send the same duplicate every cycle.
      await $.respond({ status: 200, body: { ok: true, duplicate: true } });
      return $.flow.exit(`duplicate delivery ${deliveryId} — skipping`);
    }
    // TTL (seconds): 7 days comfortably outlives retries and re-sends
    // while keeping the store from growing forever.
    await this.db.set(key, new Date().toISOString(), { ttl: 60 * 60 * 24 * 7 });
  },
});
```

**When to mark the delivery as seen.** The step above records the delivery ID _before_ the processing steps run. Whether that ordering is correct depends on the trigger's **HTTP Response** setting:

- **"Return HTTP 200 OK immediately" (Pipedream's default)** — the relay is acked before any step runs, so it never retries a mid-workflow crash. Marking early costs nothing (there is no retry to lose), but a crashed run loses the trade with no recovery path.
- **"Return a custom response from your workflow"** (`$.respond()` / trailing HTTP-response step) — a mid-workflow crash sends no response, so the relay counts the delivery as failed and re-sends it: that retry is your safety net. Keep the `db.has` check at the top, but move the `db.set` to the **end** of the workflow, after processing succeeds. If you mark early, the re-send of a crashed run is dropped as a "duplicate" and the trade is lost — the consumer-side twin of the relay's own mark-after-notify rule: record "done" only after the work is done. (The final step rebuilds the key from `steps.trigger.event.headers["x-delivery-id"]` — trigger data is visible from every step — or reads it from the dedup step's `$return_value`; attach the same Data Store prop to that step.)

#### A known gap you can safely ignore

`deliveryId` is derived from the broker's execution identifiers, and some brokers report **different identifiers on their real-time (WS) and polling (REST) paths** for the same order. On such brokers, a failure-path re-send — a delivery that reached you but looked failed to the relay, later re-sent by the poller — can carry a _different_ `deliveryId`, which step 2 won't catch.

The relay already suppresses this server-side (execution-id dedup, dedup aliases for identifiers that differ only in form across paths — e.g. IBKR combo-leg execIds — order-level dedup, and in-flight deferral), so it can only slip through on a narrow failure path. Closing it consumer-side is broker-dependent: deduplicating on `data[].orderId` within a window of roughly twice the poll interval works for Kraken, but **not for IBKR** — its real-time and polling paths report unrelated order identifiers (and combo legs differ per leg), so there is no field to match on. It is also easy to get wrong: a too-eager `orderId` check silently drops legitimate later fills for the same order, which is worse than the duplicate it prevents. For most consumers, the right call is to accept the rare duplicate.

### FX Rate Enrichment

Each outbound Trade can optionally include FX rate information so downstream systems can convert `cost` into a single reporting currency. Opt in via `.env`:

```env
FX_RATES_ENABLED=true
FX_RATES_BASE_CURRENCY=EUR
# Optional — enables historical rates for any trade date:
#FX_RATE_API_KEY=your-exchangerate-api-key
# Optional — retention for cached historical rates in the meta DB (default: 730):
#FX_CACHE_RETENTION_DAYS=730
```

**Convention:** `fxRate` is expressed as _units of `fxRateBase` per 1 unit of `currency`_, so `cost * fxRate = cost_in_base`. Example: for a USD trade with base EUR, `fxRate ≈ 0.835` (i.e. `1 USD → 0.835 EUR`).

**With an API key** ([exchangerate-api.com](https://www.exchangerate-api.com)) — the relay uses the `/history/{base}/{YYYY}/{M}/{D}` endpoint to fetch the trade-day rate. Rates are cached in-memory and persisted to the `relay-meta` Docker volume so restarts don't refetch.

**Without an API key** — the relay falls back to the keyless [open.er-api.com](https://open.er-api.com) latest endpoint (no history available). Trades older than today ship with `fxRate=null` and a human-readable reason appended to the payload's `errors` array:

```json
{
  "broker": "ibkr",
  "relayId": "ibkr",
  "type": "trades",
  "data": [{ "orderId": "123", "currency": "USD", "fxRate": null, "fxRateBase": null, "fxRateSource": null, ... }],
  "errors": ["Trade 123: historical FX unavailable (trade date 2026-04-10 < today 2026-04-19; set FX_RATE_API_KEY to enable historical lookups) — fxRate omitted"]
}
```

**Currency detection** is per-relay:

- **IBKR** — lifted directly from the Flex XML `currency` attribute / bridge `contract.currency`.
- **Kraken** — resolved from the pair's quote side. Known stablecoins are normalised (`USDT`/`USDC`/`DAI`/`PYUSD`/`TUSD`/`FDUSD`/`USDP` → `USD`; `EURT`/`EURC` → `EUR`; `GBPT` → `GBP`). Crypto-quoted-in-crypto pairs (e.g. `ETH/BTC`) ship without `fxRate`.

Upstream failures, unknown currencies, and missing API keys are isolated per-trade: a single bad lookup never prevents a trade from shipping.

### Debug Webhook Inbox

To test webhook delivery without hitting production services, set `DEBUG_WEBHOOK_PATH` in `.env`, to the output of `openssl rand -hex 16`:

```env
DEBUG_WEBHOOK_PATH=0123456789abcdef0123456789abcdef
#MAX_DEBUG_WEBHOOK_PAYLOADS=100
#DEBUG_LOG_LEVEL=INFO
```

This starts the `debug` container and reroutes all webhook delivery to an in-memory inbox at `/debug/webhook/<path>`. The real `TARGET_WEBHOOK_URL` is ignored while this is set.

**The path is the only protection of the inbox.** It has no login, it is on the public domain, and whoever has the path reads every captured payload with its headers, the custom header of your real receiver included. So the path must be random, and `make sync` and `make deploy` refuse one under 32 characters. The local stack, which listens on this machine only, takes any path.

**Inspect captured payloads:**

```bash
# View all stored payloads
curl -s https://trade.example.com/debug/webhook/0123456789abcdef0123456789abcdef | python3 -m json.tool

# Clear the inbox
curl -s -X DELETE https://trade.example.com/debug/webhook/0123456789abcdef0123456789abcdef
```

**Stream payloads in real time** — set `DEBUG_LOG_LEVEL=DEBUG` and tail the container logs:

```bash
make logs S=debug
# or: docker logs -f debug
```

Payloads are logged at DEBUG level (full payload + headers). At INFO level (default), only a count summary is logged. Log rotation is aggressive (`max-size: 10k`) so sensitive data does not accumulate on disk; the other containers keep more (see [Live Logs](#live-logs)).

To disable, remove or comment out `DEBUG_WEBHOOK_PATH` and run `make sync`. The container stops automatically (`DEBUG_REPLICAS=0`).

**What still waits when you add or remove the variable.** The change applies when the relay restarts:

| Queued                           | You add the variable                                                                                  | You remove the variable                                   |
| -------------------------------- | ----------------------------------------------------------------------------------------------------- | --------------------------------------------------------- |
| A webhook's retry, without it    | It goes to the inbox and counts as delivered: the webhook's own destination never gets it             | —                                                         |
| A trade in the queue, without it | It waits, and is written to its own destination once you remove the variable, unless it expires first | —                                                         |
| Either, while it was set         | —                                                                                                     | It ends as `failed`, and never reaches a real destination |

**Make the inbox reject a request.** A `POST` carrying an `X-Debug-Respond-Status` header is answered with that status (400 to 599) and is not captured. A webhook notifier sends it as its custom header: in the web console set the header name to `X-Debug-Respond-Status` and its value to `503`, and that notifier fails while the others succeed.

### Trying notifiers with fake fills

The relay can take made-up fills and send them through the real path: dedup, the notifiers, the delivery records, then marking. Where they go depends on the stack:

| Stack                  | `DEBUG_WEBHOOK_PATH` not set                                                      | `DEBUG_WEBHOOK_PATH` set |
| ---------------------- | --------------------------------------------------------------------------------- | ------------------------ |
| Local (`make dev`)     | To the notifiers of your local console, **at their real destinations**            | To the debug inbox       |
| Droplet, and any other | Refused: the route does not exist, and `FAKE_FILL_RELAYS` stops the relay's start | To the debug inbox       |

The relay knows that it is the local stack from an argument of its start command, which only `docker-compose.local.yml` passes. No variable stands for it, so an env file copied to the droplet does not change this. A receiver can recognise a made-up trade: its `raw` holds `"fakeFill": true`, and its ids start with `FAKE-` unless you choose them.

```bash
make fake-fill                                 # a buy of 1 FAKE at 100, relay ibkr
make fake-fill SIDE=sell SYMBOL=ACME VOLUME=3 PRICE=50
make fake-fill RELAY=kraken
make fake-fill EXEC_ID=FAKE-1 ORDER_ID=ORD-1   # the same fill again
make fake-fill COUNT=30                        # 30 trades in one payload, a second apart
```

The command sends to the local stack. Unlike `make poll`, it ignores `DEFAULT_CLI_ENV`, so a made-up fill goes to the droplet only when asked for with `ENV=prod`.

Each call is a new trade unless `EXEC_ID` and `ORDER_ID` are given. A fill that was already marked processed is dropped by dedup when sent again. When every notifier fails, the command prints the error, exits non-zero and the fill stays unmarked: run it again with the same `EXEC_ID` and `ORDER_ID` to send it again, as the relay's own retry would.

A relay must be loaded for the route to use. `FAKE_FILL_RELAYS=ibkr` loads one without its broker adapter (no poller, no listener, no credentials used); the `.env.local` template sets it. A relay listed in `RELAYS` accepts fake fills too, next to its real ones.

A fake fill becomes the [latest trade](#latest-trades-and-the-preview-of-sandbox-code) of a relay of `FAKE_FILL_RELAYS`, marked as made up, until the next start of the relay. It never does on a relay listed in `RELAYS`.

To see how the [delivery records and retries](#delivery-records-and-retries) behave, set `DEBUG_WEBHOOK_PATH=local-dev` in `.env.local`, start `make dev`, open the console and add notifiers pointing anywhere (every webhook then goes to the debug inbox, which can play a failing destination):

| You do                                                                                       | You should see in "Last delivery"                                        |
| -------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| Two notifiers, the second with the header `X-Debug-Respond-Status` = `503`; `make fake-fill` | First: Healthy, one payload in the inbox. Second: Retrying               |
| Remove the header from the second notifier within about 9 minutes                            | Its next retry delivers: Healthy, a second payload in the inbox          |
| Leave the header until the retries run out                                                   | Failing, "1 lost delivery in the last 24 h". Final: it is not sent again |
| Set the header value to `400`, then `make fake-fill`                                         | Failing at once, with no retry                                           |
| Pause a notifier, then `make fake-fill`                                                      | Paused; nothing is sent to it, then or later                             |
| One enabled notifier only, with the `503` header; `make fake-fill`                           | Failing; the command reports the fill as not marked                      |

The same route over HTTP: `POST /relays/{relay}/fake-fill` with `Authorization: Bearer <API_TOKEN>` and a JSON body `{"side": "buy"|"sell", "symbol": "...", "volume": 1, "price": 100, "execId": "...", "orderId": "...", "count": 1}` (only `side` is required; `count` is 1 to 100, and above 1 each trade gets its number at the end of both ids).

### Operational Alerts

The relay can email the operator via [Resend](https://resend.com/) when fills stop flowing — a broken destination (quota-exhausted webhook, dead URL, malformed receiver) or a broken source (expired Flex token, logged-out IB Gateway) — so it surfaces immediately instead of being buried in `docker logs`.

Alerting is **opt-in**. If `RESEND_API_KEY` or `ALERT_REPORT_EMAIL_TO` is unset, the alerter is a silent no-op. Enable it by setting both required vars in `.env`:

```env
RESEND_API_KEY=re_xxxxxxxxxxxx
ALERT_REPORT_EMAIL_TO=ops@example.com
#ALERT_EMAIL_FROM=alerts@example.com   # optional, defaults to onboarding@resend.dev
#ALERT_COOLDOWN_MINUTES=60             # optional, default 60
```

**What triggers an alert.** Each notifier failure (per-backend, after retries exhaust) fires one email. Partial-success cycles still alert on the failing backend; with the [Web Console](#web-console) enabled that backend is then retried, and a second email follows only if every retry fails (see [Delivery records and retries](#delivery-records-and-retries)). The body includes:

- Notifier class, relay name, suffix, shortened destination URL: the user, the password and the query are left out, and the last part of the path is `***`. An address without a scheme or a host is shown as `<redacted>`
- Attempt count and the underlying exception message — including the receiver's response body excerpt (e.g. `"You've exceeded your daily quota"`). The relay shortens the URL in that message in the same way, but shows the receiver's own text as it came
- Timestamp and a CTA pointing the operator at logs

For a notifier managed in the [Web Console](#web-console), the alert gives its name and id in place of the suffix, and only a short failure reason (`HTTP 503`, `ExchangeTimeoutError`): the full message names the destination and quotes what the receiver answered, and the console keeps the webhook URL encrypted. The relay logs name the same id on every line about a delivery. Open `https://trade.example.com/console/notifiers/<id>` to see which notifier it is and where it sends.

**Listener drop alerts.** The IBKR/Kraken listener also emails when it drops fills instead of delivering them (see [Operational notes](#operational-notes)):

- **Stale fills ignored** — fills executed more than `LISTENER_MAX_FILL_AGE_HOURS` ago (typically a WS feed replaying old events). One email per relay per cooldown window; every dropped fill is logged.
- **Fills not delivered** — a send rejected with 4xx by every notifier (e.g. a quota-exhausted Pipedream answers 400), or still failing after the `LISTENER_RETRY_DELAYS_S` retries. One email per order. The fills are **not** marked processed, so resend them manually if the receiver needs them.

**Outage alerts.** Every poller and listener reports each check to an outage tracker. A failure streak shorter than `OUTAGE_ALERT_MINUTES` (default 15) stays silent, so routine blips — IB Gateway's ~1-minute nightly restart, a single 503 — never alert. Past that, the relay emails the last error, then a reminder every `ALERT_COOLDOWN_MINUTES` for as long as the outage lasts, and a recovery email once it clears. What counts as a failure:

- **Poller** — the broker fetch failed (e.g. `Flex SendRequest failed: [1018] Too many requests`) or the cycle crashed. A webhook delivery failure does not count: it has its own alert above.
- **Poller rejected — alerts at once.** When the broker rejects the configuration itself — expired or invalid token, invalid query, IP restriction, IBKR's `[1025] Too many failed attempts` lockout — no retry can fix it, so the first failure emails a "needs action" alert without waiting for `OUTAGE_ALERT_MINUTES`. The poller then **pauses for 2 hours** before retrying instead of its usual interval: more failed attempts cannot succeed and can trigger a broker lockout (IBKR's `[1025]`). Redeploying with the fix restarts it immediately. Reminders follow each failed retry (so about every 2 hours) and the recovery email works as above.
- **Listener** — checked every minute: the WebSocket is down, or the relay's health probe of the broker side fails. For IBKR the probe is ibkr_bridge's `GET /health`, which reports whether the bridge is connected to IB Gateway; the relay's own WebSocket to the bridge stays up when the Gateway logs out, so without the probe that outage is silent.
- **Listener stopped** — an unrecoverable listener error (e.g. a Kraken API key without WebSocket permission) alerts at once, since the listener will not reconnect.

Outage state is in-memory. Restarting the relay mid-outage (e.g. `make sync`) restarts the clock — if the outage persists, a "needs action" failure alerts again on the first failed poll, any other outage `OUTAGE_ALERT_MINUTES` after the restart — and an outage that recovers after the restart sends no recovery email.

**What does NOT go in the email.** The trade payload itself is intentionally omitted — it can contain account IDs and execution data. Listener drop alerts list one summary line per dropped fill (time, side, symbol, volume, price, `orderId`, `execId`) and never the raw broker data.

**Recipient privacy.** Logs mask the recipient address (`ops@example.com` → `o***@e***.com`), including inside Resend error responses that echo it.

**Throttling.** The first failure for a given destination fires immediately. Subsequent failures within `ALERT_COOLDOWN_MINUTES` (default 60) are suppressed. State is in-memory: a container restart with a still-broken destination re-fires once, which is itself useful signal.

**Best-effort guarantee.** Alert delivery never raises, never affects the retry/mark-processed contract. A misconfigured `ALERT_COOLDOWN_MINUTES`, a Resend outage, or a network error all log a single line and are otherwise invisible to the relay.

## Web Console

A web UI to manage notifiers, at `https://trade.example.com/console/`. It is off unless `WEB_CONSOLE_ENABLED=true`, and is being built in phases ([plan](docs/console-plan.md)): today it covers **notifiers** — list, add, edit, pause, delete, send a test delivery, and see each notifier's last delivery. Relays, alerts and trade history come later.

With the console enabled, notifiers are no longer read from env vars. They live in the console db, and **every change applies to the running relays at once — no redeploy, no restart**. The relay also keeps a record of every delivery per notifier, and retries a notifier that failed while another one succeeded (see [Delivery records and retries](#delivery-records-and-retries)).

### Enabling it

```bash
# .env
WEB_CONSOLE_ENABLED=true
CONSOLE_PASSWORD=<at least 15 characters — openssl rand -base64 24>
#CONSOLE_USER=admin   # the user name to sign in with; "admin" unless set
```

```bash
make encryption-key ENV=prod   # creates .secrets/encryption_key on this machine
```

The relay encrypts the secrets it stores with that key and does not start without it. Keep a copy of the file away from this machine and from the droplet, for example in a password manager: see [Encryption of stored secrets](#encryption-of-stored-secrets).

> **Upgrading:** `CONSOLE_PASSWORD` needed 12 characters before and needs 15 now. With a shorter one the relay does not start, and `make sync` stops before pushing it. Replace it before deploying. Everyone signs in again once after the upgrade. A deployment that already runs the console also needs the encryption key above: `make sync` and `make deploy` stop before sending anything when it is missing.

On the **first boot** with the flag on, the notifiers configured in env (`NOTIFIERS`, `TARGET_WEBHOOK_URL`, `WEBHOOK_SECRET`, … including relay-prefixed overrides) are imported into the console db **once**:

- A relay with no relay-prefixed notifier var uses the generic config. If every relay does, it becomes one notifier for **all relays**; otherwise it is scoped to the relays that use it.
- A relay with any relay-prefixed notifier var (e.g. `IBKR_TARGET_WEBHOOK_URL`) gets its own notifier, scoped to that relay.

Then deploy with `make sync LOCAL_FILES=1` (or `make deploy`) and open `https://trade.example.com/console/`. If the droplet already runs a version that includes the console, `make sync` is enough.

From then on **the console db wins on every boot**. The notifier env vars are ignored — a startup warning names the ones still set — and `make sync` no longer fails on them. It only warns, at the end of its output, when they would fail the first-boot import, because it cannot tell whether the console db on the droplet is already seeded. Turning the flag back off returns to env-only behaviour; the console db is kept but not read. The console API stops answering at once, but the `console` container (the static UI) is not removed by `make sync` — remove it on the droplet with `docker compose rm -sf console`.

The console db is a SQLite file (`console.sqlite`) on the `relay-config` Docker volume, so it survives deploys. The settings and secrets of every notifier are [encrypted](#encryption-of-stored-secrets) in it. The admin's password is stored as an Argon2id hash.

Every notifier, every connected Google account and every delivery record belongs to a user. The admin is the only user today and owns all of them.

**Upgrading.** The console db and the deliveries db carry a schema version. The relay refuses to start on a file of another version, older or newer, and does not convert it. After an upgrade that changes the schema, delete the file the message names: the next start creates a new one. Deleting the console db loses the notifiers set up in the console (those defined in env are imported again) and the connected Google accounts; the retries that were waiting are then not sent, and the console no longer shows the earlier delivery records. Deleting the deliveries db loses the delivery records, the retries that were waiting and the trades that were waiting in the [trade queue](#the-trade-queue), and turns the latest trade of every relay back on.

### Using it

Sign in with the user name `admin` (or `CONSOLE_USER`, if set) and `CONSOLE_PASSWORD`. The page lists the notifiers; a row opens a side panel to edit one, and **Add notifier** opens the same panel empty. When [Google accounts](#google-accounts) are set up, it first asks what to add: a webhook, or a [Google Sheet notifier](#google-sheet-notifiers).

- **The list shows only the host of each destination.** A webhook URL often carries a token in its path, so the full URL appears only in the edit panel.
- **Stored secrets are never shown.** The signing secret reads "Set · ends in a3f9"; **Replace** is the only way to change it. Leaving it alone keeps it.
- **Send test** delivers one signed request built from the values in the form, saved or not, and shows the real outcome (status and time taken). It saves nothing.
- **The console warns before delivery stops** — when pausing or deleting a notifier would leave a relay with no enabled notifier — and shows a banner while that is the case.
- **Last delivery** shows each notifier's state: **Healthy** (its last delivery went through), **Retrying** (a delivery is waiting for its next retry), **Failing** (its last delivery failed and is not retried), **Waiting** (trades wait for a [limit](#limits-of-the-google-sheet-notifiers) of a Google Sheet notifier: nothing is wrong), **No deliveries yet** (also for a Google Sheet notifier that was turned on again after its last delivery failed), **Paused** (in red with the reason when [RelayPort paused it](#when-relayport-pauses-a-google-sheet-notifier)), or **Unknown** when the delivery records cannot be read. A Google Sheet notifier reads **Not connected** once its Google account is disconnected, and **Access ended** when Google ended the access to it, whatever was delivered before: nothing can be written until the sheet is chosen again or the account is reconnected. A line under it counts the deliveries the relay gave up on in the last 24 hours.
- **Google accounts** lists the accounts you [connected](#google-accounts), once there is one: whether RelayPort still has access, which notifiers use each, **Disconnect**, and how to repair an access that ended.
- The page refreshes every 20 seconds, except while a form is open. The Google accounts refresh every 5 minutes, and at once when a notifier reports a new problem.

### What to know before changing notifiers

- **A disabled notifier is skipped, not queued.** Trades that arrive while it is disabled are never sent to it later, and a pending retry that comes due while it is disabled is dropped. Each skipped delivery is recorded.
- **Trades that already wait for a Google Sheet stay while its notifier is disabled**, until their time is up, and are written if it is enabled before then. Deleting the notifier deletes them. The console says so first, with their number.
- **With no enabled notifier, the relay is in dry-run:** fills are still marked processed and are **not** delivered anywhere, exactly like an empty `NOTIFIERS` today. Deleting or disabling your last notifier silently stops delivery.
- **A notifier's scope** is either all relays (including relays added later) or a list of relays.
- **`DEBUG_WEBHOOK_PATH` still overrides every webhook destination.** The console shows a banner while it is set (the API reports it as `debugOverrideActive`).

### Encryption of stored secrets

With the console enabled, the relay encrypts these before it stores them (AES-256-GCM):

- the settings and secrets of every notifier: URL, signing secret, header name and value;
- of every connected Google account: the token Google gave, the email address and Google's id of the account;
- the payload of a delivery that waits for a retry;
- the [latest trade](#latest-trades-and-the-preview-of-sandbox-code) of each relay and source.

It also replaces the dedup keys of option assignments, exercises and expiries, which contain the account id and the price, with a keyed hash. A Google account is recognised by a keyed hash of its id as well. Names, states, dates and short failure reasons stay readable, so **do not put a secret in a notifier's name**.

**The key** is a file, `.secrets/encryption_key`, that you create on your machine with `make encryption-key`. `make sync`, `make deploy` and `make resume` send it to the droplet, where only the `relays` container can read it. It is in no env var, image or commit. The local stack and the E2E stack have their own keys (`.secrets.local/`, `.secrets.test/`), which `make dev` and `make e2e-up` create and which are never sent anywhere. For `make local-up` with the console on, create it with `make encryption-key ENV=local`. With the console off, no key is needed and none is sent.

> **Keep a copy of `.secrets/encryption_key` outside your machine and the droplet.** Without it nobody can read the stored secrets, not even with a backup of the databases. Do not keep it in the same place as those backups.

A key is never replaced by accident: these commands stop, with nothing sent, when the droplet uses another key than the one on your machine, and the relay stops, with nothing changed, when the key is not the one its databases were encrypted with.

**What it protects against:** someone who gets a copy of the databases, such as a volume backup, or a bug that exposes stored rows. **What it does not protect against:**

- Someone with root on the droplet, control of the relay, or a snapshot of the droplet, which includes the one `make pause` makes: they hold both the key and the data.
- Someone who can change the database files: they can put an old value back, or delete one. They can also replace a value with one of their own, by making a file look like one from before encryption: at its next start the relay encrypts what it finds in such a file and uses it from then on. That can change where a notifier sends trades, or what a waiting retry sends.
- Older copies: snapshots and backups made before the upgrade, and disk blocks the file system has freed but not yet reused.
- `.env`, where the webhook secrets you configured before the import stay readable until you remove them.
- The fill audit log on the `relay-logs` volume, which holds trades in readable form for 30 days.

#### Changing the key

```bash
make encryption-key ENV=prod CHANGE=1   # new key; the old one becomes encryption_key.previous
make sync                               # sends both; the relay encrypts everything again
make encryption-key ENV=prod FINISH=1   # deletes the old key, here and on the droplet
```

The last command asks the relay first, and keeps the old key if anything still needs it. Backups made before the change can only be read with the old key: keep your copy of it for as long as you keep them. If somebody may have both an old key and an old copy of the databases, changing the key does not help: replace the webhook secrets at the receivers.

Turning the console on or off, or changing the key, while an option is assigned, exercised or expires can produce one duplicate webhook for that trade. No trade is lost.

#### If the key is lost

If only the file on your machine is gone, the droplet still has the key: copy it back.

```bash
scp -i ~/.ssh/relayport root@1.2.3.4:/opt/relayport/.secrets/encryption_key .secrets/
chmod 600 .secrets/encryption_key
```

With no copy left anywhere, the stored secrets cannot be recovered. Trades keep flowing if you turn `WEB_CONSOLE_ENABLED` off and run `make sync`: the relay then uses the notifiers defined in env. To start the console again with empty databases, create a new key and move the encrypted files away. For a console db the relay reports as damaged, only move the files away: the key stays the same.

```bash
# On your machine
make encryption-key ENV=prod

# On the droplet (make ssh), in /opt/relayport
docker compose stop relays
docker compose run --rm --no-deps relays sh -c \
  'cd /data/config && mkdir unreadable && mv *.sqlite* unreadable/'
rm -f .secrets/encryption_key .secrets/encryption_key.previous

# On your machine
make sync
```

The relay then imports the notifiers from env again, as on a first boot. The delivery history and the retries that were waiting are gone. Trades already marked as processed are not sent again.

A local or E2E stack keeps its databases when you delete its key file, and then does not start. Restore the file, or delete that stack's `relay-config` volume.

### Delivery records and retries

With the console enabled, the relay writes one record per payload, relay and notifier to a deliveries db (`deliveries.sqlite`, next to the console db on the `relay-config` volume). A record is in one of five states:

| State       | Meaning                                                                                    |
| ----------- | ------------------------------------------------------------------------------------------ |
| `delivered` | The notifier accepted the payload                                                          |
| `retrying`  | It failed while another notifier succeeded; the relay sends it again on the schedule below |
| `waiting`   | Its trades are in the [trade queue](#the-trade-queue), which writes them in parts          |
| `failed`    | It failed and no retry is queued (see below)                                               |
| `skipped`   | The notifier was paused, so nothing was sent                                               |

What this changes, and what it does not:

- **With one notifier per relay, delivery behaves exactly as without the console.** A failed delivery leaves the fills unmarked and the poller or listener sends them again, as described in [Delivery semantics](#delivery-semantics). The record reads `failed` until a later attempt succeeds; if that attempt carries other fills as well it is a new delivery with its own record, and the first one stays as the record of a failed attempt.
- **When every notifier of a relay fails, the same applies:** nothing is marked, and the relay re-sends to all of them.
- **When one notifier fails and another succeeds**, the fills are marked processed and only the failed notifier is retried. Without the console that delivery was lost with only an alert email. The retry sends the same payload, with the same `deliveryId`, after each delay in `DELIVERY_RETRY_DELAYS_S` (default 1 min, 5 min, 15 min, 1 h, 6 h). It uses the notifier's settings at the time of the retry, so correcting a URL or a secret fixes the pending retries too.
- **Only 5xx, timeouts and network errors are retried.** A 4xx is recorded as `failed` at once, as everywhere else in the relay.
- **When the last retry fails, or a retry gets an error that is not retried** (such as a 4xx), the record becomes `failed` and one alert email, "delivery failed, no more retries", is sent per notifier (subject to `ALERT_COOLDOWN_MINUTES`). The trades are already marked processed, so they are not sent to that notifier again.
- **A notifier that already has a delivery is not sent it again** when the relay has to re-send the same payload (for example after a crash between the send and the mark). This holds only when the re-sent payload holds the same trades; if new fills joined it, it is a different delivery and can reach that notifier twice.
- **A retried payload can arrive after newer ones.** Trades are in time order within one payload, not across payloads.
- **A retry that comes due while its notifier is paused is dropped** (recorded as `skipped`). Turning the notifier back on before then lets the retry go ahead. Deleting a notifier ends its pending retries as `failed`.
- **A retry queued while `DEBUG_WEBHOOK_PATH` is set only ever goes to the debug inbox.** If the relay runs without it by the time the retry is due, the record ends as `failed` and nothing is sent.
- A payload waiting for a retry is stored, encrypted, in the deliveries db until it is delivered or given up on, then removed. Records are kept `DELIVERY_RETENTION_DAYS` (default 30). The file is owner-readable only.
- `poll --replay`, test deliveries and the listener's preliminary (no-commission) sends are not recorded.

If the deliveries db itself cannot be written, deliveries still go out. The one exception: when a notifier fails while another succeeds and the retry cannot be stored, the fills are left unmarked and the relay re-sends them, so the notifier that succeeded can receive the payload twice.

### The trade queue

> Used by the [Google Sheet notifiers](#google-sheet-notifiers). Webhooks do not use it.

A webhook receives a payload while the relay polls or listens. A destination that is slow, or that adds a row each time it is sent a trade, cannot be handled that way: a write that takes a minute would hold up the relay, and a write that is repeated adds the row twice. For such a notifier the relay stores the trades first and writes them afterwards.

- **Storing counts as delivering.** Once the trades are committed to the deliveries db, encrypted, the fills are marked processed, also when that notifier is the only one. If they cannot be committed, nothing is marked, the relay sends the fills again and the host gets an alert email.
- **A worker writes them**, in parts of at most 25 trades, one part at a time per user. Users take turns, so one user's backlog, slow code or slow destination does not hold up another's trades by more than one part.
- **A trade is deleted as soon as it is written.**
- **A failure is tried again** after 1, 5 and 15 minutes, 1 hour, then every 6 hours, for as long as the notifier keeps unsent trades: 0 to 30 days, 7 by default, counted from when the trade was stored. Saving the notifier tries at once, and so does **Try again now**, next to the last problem in the notifier's form. It waits up to 10 seconds for the try and then says what became of it. It can be asked 3 times a minute for one notifier, and it repairs nothing: a try that fails again is recorded like any other. When a trade's time is up it is deleted and recorded as not delivered.
- **A paused notifier keeps the trades that already wait** until their time is up, and writes them if it is turned on again. Trades that arrive while it is paused are skipped. Deleting a notifier deletes its waiting trades.
- **With 0 days no trade is stored** (in the console: **Save the trade and try again** turned off). [The last error of your code](#the-last-error-of-your-code) still is, unless you turn that off. The trades are sent directly, within 15 seconds, in the same parts of 25. If that fails and another notifier received them, this one never gets the rest; if it is the only notifier, the relay sends the fills again as it does for a webhook, without the trades that were written. A direct send does not wait for a limit either: over one it stops, and what follows is the same.
- **At most 5,000 trades and 64 MB wait per user.** A payload is accepted whole while the user is below both; above, new trades are handled as with 0 days. The user gets an email from 4,000.
- **A trade is stored once per notifier**, also when the relay sends it again with other fills after a crash. One case remains: an order that gained a fill between the commit and a crash is written as two rows, one for the first fills and one for all of them.
- **A write that got no answer may have arrived.** It is sent again, no sooner than 15 minutes later, then 1 hour later, and after three in a row that part is given up and recorded as not delivered, because each could have written it. The waits are there so that a destination that does not answer for some minutes costs no trade. For the same reason **Try again now** does nothing while a write is going on or got no answer; saving the notifier still tries at once. A direct send counts the same way, for each trade. A relay that is killed between a write and the record of it sends that part again at its next start, for the same reason.
- **A limit makes trades wait, and is not a failure.** Before each part, the relay checks the [limits](#limits-of-the-google-sheet-notifiers) on writes and rows. Over one, all trades of that notifier wait until there is room, and are then written. The user's code is not run and the destination is not asked meanwhile. Nobody is emailed, and the time a trade is kept does not get longer.
- **On a stop, the relay lets the writes that are going on finish**, for up to 8 seconds, and begins no new one. This applies with the console enabled; without it the relay stops as before.

**Emails.** The owner of a notifier is told when it fails for the first time, a day before RelayPort [pauses it](#when-relayport-pauses-a-google-sheet-notifier) and when it is paused, when trades were not delivered (one email per notifier and day, covering everything since the previous one), when 4,000 trades wait, and when Google ended the access to a [connected account](#google-accounts). Such a notifier writes trades only, so it cannot carry the errors found while reading the broker's data: when every enabled notifier of a relay is one, the relay's owner gets one email per relay and day with the number of errors, never their text. Until users have an email address of their own, these go to `ALERT_REPORT_EMAIL_TO` when the owner is the admin, and are only logged otherwise. The host is told when the queue cannot be written, when writes fail because of a problem on the server (such as a user code sandbox that does not answer), and when a trade that is due has waited 15 minutes for its turn. No email holds a trade, the user's code or the text of an error.

**Numbers.** For each run of a user's code for a delivery, the relay records the number of trades, the size, the time it waited and ran, and how it ended, for 30 days. They are in the deliveries db (`user_code_runs`) and not shown in the console yet.

### Latest trades and the preview of sandbox code

For a [Google Sheet notifier](#google-sheet-notifiers), a user writes a little JavaScript that turns a trade into the row of a sheet. To write it, they need to see what their trades really hold: `raw` differs per broker and per source. The form of the notifier shows both below.

**The latest trade.** With the console enabled, the relay keeps the latest trade it sent from each source (such as `flex` and `commissionReportEvent` for IBKR), for each relay. It is stored encrypted in the deliveries db, and only the relay's owner can read it.

- The next trade from the same source replaces it. A trade over 32 KB is not kept: the earlier one stays.
- **It can be turned off per relay**, in the form of a Google Sheet notifier or with `PATCH /relays/{id}`, which deletes what is stored for that relay. It is on by default.
- Replays, test deliveries and preliminary fills are never kept.
- When it cannot be stored, the trade is delivered all the same.
- When a relay is removed from `RELAYS`, its latest trades are deleted at the next start. Whether it keeps them is remembered.

**The preview** (`POST /sandbox-code/preview`) runs unsaved code on four invented trades (a stock buy, a stock sell, an option, a crypto trade) and on the user's latest trades. The code runs in the `user_code_sandbox` container, never in the relay. **On the droplet that container runs only when a Google OAuth client is set** ([Google accounts](#google-accounts)); without it a preview answers `503`. The local stack always has it.

```bash
# BASE and AUTH as in the example at the end of this section
curl -s "$BASE/sandbox-code/preview-trades" -b "$AUTH"

curl -s -X POST "$BASE/sandbox-code/preview" -b "$AUTH" \
  -H 'X-RelayPort-Console: 1' -H 'Content-Type: application/json' \
  -d '{"sandboxCode": "const { trade } = $context; return [trade.symbol, trade.volume, trade.raw.accountId]", "relays": null}'
```

- The code is the body of a function, at most 10 KB. It reads the trade and its relay from [`$context`](#google-sheet-notifiers), and returns the cells of one row.
- `relays` is `null` for the latest trades of all your relays, a list of relay ids, or `[]` for the invented trades only.
- `results` has one entry per trade, with its `cells` or an `error` (`message`, `line`). When the code fails as a whole, for instance because it does not parse, `results` is empty and the `error` is at the top.
- At most 25 trades fit in one run. `leftOutTradeCount` says how many of the oldest did not.
- **A trade can have several fills** (`fillCount`). `raw` is that of the first one, while the price, volume, cost and fee cover all of them.
- A user can run one preview at a time and 20 per minute, and change the settings of their relays 20 times per minute. The previews of all users run one after the other, each user in turn: one that waits more than 12 seconds for its turn answers `503`, and can be sent again.

### Authentication

`POST /console/api/session` with a user name and a password returns a session cookie (`HttpOnly`, `Secure`, `SameSite=Strict`, scoped to `/console`). Every other console route requires it. The relay `API_TOKEN` is **not** accepted on console routes.

- **There is one user today, the admin**, defined by `CONSOLE_USER` (default `admin`) and `CONSOLE_PASSWORD`. Every start of the relay updates the admin from those two variables, so changing them in `.env` and running `make sync` is how the login is changed, and access to the droplet is always enough to get back in. The relay stores an Argon2id hash of the password, never the password.
- A wrong user name and a wrong password get the same answer (`401`, "Invalid user name or password").
- Every state-changing request (`POST`, `PATCH`, `DELETE`, including the login) must carry an `X-RelayPort-Console` header, with any value.
- Sessions last `CONSOLE_SESSION_HOURS` (default 24) and survive relay restarts. A start with a changed `CONSOLE_PASSWORD` signs the admin out everywhere; changing only `CONSOLE_USER` does not.
- Logins are throttled: 5 failed attempts per client in 15 minutes, then `429` with `Retry-After`. A successful login forgets the failed ones, and a client has 20 logins in 15 minutes whatever their outcome. The relay also checks at most 2 passwords at a time, and one client has 2 of the places in its short queue; a burst beyond it gets `429` too.

### Google accounts

A user connects a Google account by signing in at Google and choosing one Google Sheet there, in the form of a [Google Sheet notifier](#google-sheet-notifiers). RelayPort then has access to that file, and keeps its access to every file that was chosen this way before with the same Google account, until its access to the account ends. It cannot see the rest of the user's Drive.

**What the host sets up once.** In [Google Cloud](https://console.cloud.google.com/), in a project of its own:

1. Enable the **Google Drive**, **Google Sheets** and **Google Picker** APIs.
2. Configure the consent screen: audience "External", published ("In production"), with the scope `drive.file`. While it is in "Testing", only listed test users can sign in, and Google ends their access after 7 days.
3. Create an OAuth client of type **Web application**, with the authorised redirect URI `https://trade.example.com/console/google/return`. It must be exactly `CONSOLE_PUBLIC_URL` followed by `/console/google/return`.
4. Set the client, then `make sync`:

```bash
# .env
CONSOLE_PUBLIC_URL=https://trade.example.com

# .env.relays
GOOGLE_OAUTH_CLIENT_ID=...
GOOGLE_OAUTH_CLIENT_SECRET=...
```

`make sync` stops when one of the three is missing or wrong, and warns when `CONSOLE_PUBLIC_URL` is on another domain than `SITE_DOMAIN`. For local development use a second Google Cloud project, whose client lists `http://localhost:5173/console/google/return`, and set it in `.env.local`.

What to know:

- **A user can connect 3 Google accounts**, start 10 sign-ins per hour, list the files 10 times per minute, and the sheets of a file 5 times per minute. A sign-in must be finished within 10 minutes, in the session that started it.
- **Each connection is refreshed about once a week**, because Google ends one that is not used for six months. A connection that Google ended shows "Access ended" in the console (`endedAt` in the API), and must be repaired with the same account. Its owner gets one [email](#operational-alerts) that names the notifiers that write with it.
- **Reconnect Google** opens Google in a window of its own, so the browser must allow pop-ups for the console. It offers the files of the account's notifiers in Google's window (at most 20), then checks each one. The answer lists in `fileProblems` the notifiers whose file must be chosen again, or could not be checked (`"wasChecked": false`). The trades that wait are tried at once. Google's window needs at least one file to be picked: when they are all gone, use **Choose any Google Sheet** with the same account instead, which repairs the access too. The notifiers keep their own files.
- **Console users who connect the same Google account share its files.** Google gives the access to the account, not to one console user. Each of them finds in the list of files what any of them chose, can write to it, and can tell from it that somebody else connected the account. What RelayPort stores stays apart: nobody sees another user's notifiers, trades or code.
- **Disconnecting stops the notifiers that write with the account**: `GET /google/connections` names them. It deletes what is stored, and ends RelayPort's access at Google when no other user of this deployment connected the same Google account.
- **When Google refuses the client itself** (deleted, a wrong secret, an API that is not enabled), users get a `502` and one [alert email](#operational-alerts) goes to the host.
- **Google's code never reaches the logs.** Google returns people to an address that holds a short-lived code. Caddy and the relay leave the query of every address, and the referrer, out of their logs. **On a shared droplet the Caddy of the host project handles these requests: copy the `log` block at the top of [`infra/caddy/Caddyfile`](infra/caddy/Caddyfile) into its Caddyfile.** A code that is read in a log cannot be used without the sign-in it belongs to, but it does not belong there.

### Google Sheet notifiers

A Google Sheet notifier adds one row per trade to a sheet of a Google Sheets file, through a [connected account](#google-accounts). You choose the columns by writing a few lines of JavaScript, which return the cells of the row.

**To add one**, once the host has set up [Google accounts](#google-accounts):

1. In the console, click **Add notifier**, then **Google Sheet**.
2. Give it a name, and choose the relays it applies to.
3. Click **Choose a Google Sheet**. Google opens in a window of its own (allow pop-ups for the console): sign in, and pick one file. RelayPort gets access to that file, and keeps the files that were chosen before with the same account. When an account is connected already, the files you chose before are in a list, by account: choose one there, or click **Choose another Google Sheet** for a file that is not in it.
4. Choose the **sheet** of that file that gets the rows. After a change in Google Sheets, click **Reload sheets**. A file or a sheet that is renamed later keeps getting its rows; the dashboard shows the new name once the notifier's form is opened or its sheets are reloaded, or after the next row is written.
5. Click **Add test row to sheet**, which appears once a sheet is chosen, to write one real row. It shows that the connection works, and needs neither a name nor finished code.
6. Write the **code**. The form starts with an example that works. Next to it are the fields of your latest trades, `raw` included, with their values: **Insert** puts one into the code. The editor suggests the same fields while you type.
7. Click **Run preview**, under the code, to see the rows that the code gives for your latest trades and for four invented ones. Nothing is written to the sheet.
8. Under **If a trade can't be written**, say for how many days the trade is saved and tried again (1 to 30, 7 by default; after that it is deleted from the database), or turn **Save the trade and try again** off: each trade is then sent once and not saved for later, which the API holds as 0 days. **Save the last error of the code** is on: see [below](#the-last-error-of-your-code).
9. Click **Add notifier**.

**The code** is the body of a function that runs once for each trade. What it can read is in `$context`:

| Name             | What it holds                                                                                                                                                                                                                        |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `$context.trade` | The trade, with the fields of the [CommonFill contract](#commonfill-contract): `symbol`, `side`, `volume`, `price`, … `option` is empty for anything but an option. `raw` is what the broker sent, and differs per broker and source |
| `$context.relay` | The relay the trade came from: `id` and `broker`                                                                                                                                                                                     |

```js
const { trade, relay } = $context;

return [
  trade.timestamp,
  trade.symbol,
  trade.volume,
  trade.price,
  trade.raw.accountId,
  relay.broker,
];
```

- **A field that does not exist gives an empty cell**, not an error. The form underlines a name that `$context` does not have. It cannot do that inside `raw`.
- **Use `?.` for what a trade may not have**: `trade.option?.strike`. Without it the code fails on every trade that is not an option. **Insert** and the suggestions add it.
- **When your session ends while you write**, sign in on the same page: the code is still there. It is kept in the page only, so closing or reloading the tab loses it, and the browser asks first.

What to know:

- **What a save checks:** the code parses, the account is yours, and the file and the sheet can be written to. Only what changed is checked. When Google or the sandbox does not answer, nothing is saved (`502`, `503` or `504`). A `409` means that the notifier was changed meanwhile, that Google is not set up, or that the access to the account ended: the message says which. An error that a setting can fix names it: `settings.sandboxCode`, `settings.connectionId`, `settings.fileId` or `settings.sheetId`.
- **Text stays text.** A cell that starts with `=` is written as it is, never as a formula. A cell is a text, a number, a boolean, a date or empty.
- **Dates become dates.** A text in one of these two forms is written as a real date, in UTC. `trade.timestamp` and `trade.option?.expiryDate` already have them, so return them as they are.

  | Your code returns                                       | In the sheet    |
  | ------------------------------------------------------- | --------------- |
  | `2026-12-30T14:24:53`, with a `T` between date and time | A date and time |
  | `2026-12-30`                                            | A date          |
  | `2026-12-30 14:24:53`, with a space and no `T`          | Text, as it is  |
  | `30/12/2026`, or any other form                         | Text, as it is  |

  For a date that you build yourself, put the `T` in and give the seconds: `"2026-12-30" + "T" + "14:24:53"`, or `date.toISOString()` for a JavaScript date. A `Z` or an offset such as `+02:00` may follow the time, which is then brought to UTC. To keep a timestamp as text, take it out: `trade.timestamp.replace("T", " ")`.

- **Give a date column a date format.** Google stores a date as a number, and the format of the cell shows it as a date. A new row takes the format of the rows above it. In a new sheet, select the column and choose **Format → Number → Date time** once, or it shows a number such as `46386.6`. The preview shows the text that your code returned.
- **Rows are inserted below the last filled row**, in the order of the trades, at most 25 per request: see [Where the rows go](#where-the-rows-go).
- **It writes trades only**, through the [trade queue](#the-trade-queue). Preliminary fills and errors are not written. `make poll REPLAY=N` adds the rows again.
- **A file in the bin, or that you can only view, gets no rows.** The trades wait, and are written once it is restored, for as long as the notifier keeps them.
- **`lastCodeError`** in its API view is [the last error of the code](#the-last-error-of-your-code), or `null`.
- **`limitWait`** in its API view says which limit the trades wait for (`writes_per_minute` or `rows_per_hour`) and until when they wait at least, or is `null`.
- **`lastProblem`** says what keeps the trades from being written, or is `null`. A problem from before the notifier was last turned on (**`turnedOnAt`**) is left out. **`waitingTradeCount`** says how many trades wait, or is `null` when that could not be read.
- **`pausedByRelayPort`** says when and after how many days without a written trade [RelayPort paused it](#when-relayport-pauses-a-google-sheet-notifier), or is `null`. **`pausesAt`** says from when it can be paused, during the day before, or is `null`.
- **After a disconnect** the notifier has no account: choose the sheet again in its form. Its trades wait meanwhile.
- **A test** adds one real row, with a text in the first cell. It does not run the code.
- **While `DEBUG_WEBHOOK_PATH` is set**, the code runs, the rows go to the debug inbox and Google is not contacted.
- **Limits:** 10 KB of code, 20 saves and tests per user and minute, and 5 per minute that choose another account, file or sheet, counted with the lists of sheets. For the rows, see below.

#### Limits of the Google Sheet notifiers

Google allows a project 300 writes and 300 reads a minute, and 60 of each per Google account. RelayPort stays below, and divides what there is between the users. One write holds up to 25 trades.

| Limit                                               | Value                                                                                                                                     |
| --------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| Rows per user                                       | 1,000 an hour                                                                                                                             |
| Writes, all users together                          | 250 a minute. Each comes with one read of the sheet's current name                                                                        |
| Writes guaranteed to a user                         | 5 a minute, for each user with an enabled Google Sheet notifier (fewer when there are more than 50 such users). The rest is shared by all |
| Test rows of a user without an enabled notifier     | From what is shared. When nothing is shared, as many as one more user would be guaranteed                                                 |
| Writes per Google account                           | 50 a minute, whoever uses it. Users who connected the same account are guaranteed a part of it in the same way                            |
| Other reads, such as the list of sheets in the form | 40 a minute, 8 per Google account, and 8 for the accounts of one user together                                                            |

- **Over a limit, trades wait and are written later.** The list says **Waiting** and the form says which limit it is. **Try again now** checks the limit again: it does not go around it.
- **A notifier with Save the trade and try again turned off cannot wait.** Over a limit, its trades are lost when another notifier received them, and are sent again by the relay when it is the only one.
- **Neither can a notifier that saves trades, once its user's queue is full** (5,000 trades or 64 MB waiting, see [the trade queue](#the-trade-queue)). New trades are then sent directly, and over a limit the same happens to them: lost when another notifier received them, sent again by the relay when it is the only one. A trade that is sent again is stored once the queue has room. The rows written from the queue count towards the same 1,000 an hour, so a full queue can use them up.
- **A test row counts** as one write and one row.
- **The limits per minute are held in memory**, and start at zero when the relay restarts. The rows per hour are kept.
- **The host gets an email when all 250 writes or all 40 other reads of a minute were used**, at most once a day for each, if [alert emails](#operational-alerts) are set up. It gets none when only one user or one Google account reached its own limit. A second email, at most one per `ALERT_COOLDOWN_MINUTES`, says that Google itself refused requests, of a trade or of the web console. The refusal can come from the Sheets API or from the Drive API, which has its own quota and whose requests RelayPort does not count.

**To raise the limits**, ask Google for a larger quota: in the Google Cloud console, open **Quotas & System Limits**, choose the Google Sheets API, and raise **Read requests per minute** and **Write requests per minute**, both by the same amount. Then change the constants at the top of [`services/integrations/google/request_limits.py`](services/integrations/google/request_limits.py) and deploy: RelayPort does not read Google's quota.

#### The last error of your code

When your code fails for a trade, the notifier's form says so, and **See the last error of the code** opens the error: the trade, what the code threw, and the lines of your code that led to it, as they were when it ran, with the names of their functions.

The line it came from is marked in the code, and **Show in the code** goes to it. The mark goes once you change that line, or one of the calls that led to it. It stays while you repair the cause on another line, until a trade is written. A preview marks the lines it failed on too, until you change the code.

- **An error can quote values from a trade**, such as a price or an account id, and it names the trade's symbol and time. It is stored encrypted, and only the notifier's owner can read it. It is never in an email or a log.
- **Only the last one is kept**, for each notifier. It is deleted when a trade is written and no trade that failed still waits, when the notifier is turned on or deleted, and after `DELIVERY_RETENTION_DAYS` (30).
- **It is saved by default, also with Save the trade and try again turned off**: one error, not the trade. Turn **Save the last error of the code** off (`saveLastCodeError` in the API) to keep nothing of it. The saved error is then deleted, and the form only says that the code failed, for the trades that wait too.
- A failure of another kind, such as a file that is in the bin, replaces the problem that the form shows and leaves the error of the code.

#### When RelayPort pauses a Google Sheet notifier

A notifier that keeps failing is paused: **no trade was written for 7 days**, or for as many days as it keeps unsent trades if that is more, and a try failed within the last 24 hours. A notifier without trades is left alone. Webhooks are never paused this way.

| Counts as a failure                                                     | Does not                                                                         |
| ----------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| Google ended the access, or the account was disconnected                | A [limit](#limits-of-the-google-sheet-notifiers), or trades that wait their turn |
| The file or the sheet is gone, in the bin, protected, view only or full | Google does not answer, or cannot be reached                                     |
| Your code fails, for one trade or for all                               | A problem on the server, such as the user code sandbox or its Google settings    |
| A write that got no answer                                              | Anything while `DEBUG_WEBHOOK_PATH` sends the rows to the debug inbox            |

- **You are warned a day before**, by email, in the list and in the form. One written trade ends it. A test row does not count.
- **Saving the notifier, or reconnecting its account, gives it another try**: it is not paused before a later try fails too.
- **When it is paused**, you get an email, the list shows **Paused** in red with the reason, and the form shows what to fix. As in any pause, trades that arrive meanwhile are not written later. Trades that already wait are kept until their time is up.
- **To start again**, fix the problem and turn the notifier on. The count starts again, the old problem is no longer shown, and the trades that still wait are tried at once. With **Save the trade and try again** turned off none wait, so the next trade is the first one it tries. Reconnecting the Google account does not turn it on.
- **For a relay's only notifier with Save the trade and try again turned off**, the pause also ends the relay's own attempts: until then it sends the same trades again and again, and from then on they are marked as processed.
- A relay that was stopped during that day warns first and pauses a day later. An email that cannot be sent is tried every minute, and puts the pause off by a day at most.

To see the warning and the pause on the [local stack](#envlocal--local-stack-never-pushed) without waiting for 7 days, break a notifier, for example by deleting its sheet, then:

```bash
make fake-fill                    # wait until the notifier's form shows the problem
make fake-failing-days            # as if it had failed for 6 days: the warning comes within a minute
make fake-failing-days DAYS=1     # one day more: the pause comes within a minute
```

`make fake-failing-days` exists on the local stack only, whatever `DEBUG_WEBHOOK_PATH` says. It needs a try that failed within the last 24 hours.

#### Where the rows go

RelayPort asks Google to insert the rows **below the last row that is filled from column A**. It does not read your cells: Google finds the place.

| In the sheet                                                                                    | What happens                                                                                                                |
| ----------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| Empty rows prepared below your data, with dropdowns or an ArrayFormula that shows nothing there | The rows go directly below your data, not below the prepared rows                                                           |
| A last row whose column A is empty, directly below the other rows                               | It counts as filled: the rows go below it                                                                                   |
| An empty row between your data                                                                  | The rows go below the last block of data                                                                                    |
| A total or a note below your data                                                               | Nothing is overwritten: it moves down. One in column A, or directly below the data, counts as data, so the rows go below it |
| A Google Sheets table                                                                           | The rows join the table                                                                                                     |

Two things to take care of:

- **Use column A.** Give it a header, and have your code return a value for it. In a sheet whose column A is completely empty, the test row goes to row 1 and pushes your header down. Rows for which your code leaves column A empty (`return [, trade.symbol]`) are still written, but below the last cell that holds anything in any column. An ArrayFormula fills cells down to the last row of the sheet, so there they land at the very bottom.
- **A new sheet with an ArrayFormula in row 2 needs one filled row first.** With only a header, Google inserts the rows directly below it, which pushes the formula down, and the new rows get no dropdowns. Fill in row 2 by hand once, and the rest follows.

**Through the API**, where `connectionId`, `fileId` and `sheetId` come from the sign-in and from the list of sheets:

```bash
# BASE and AUTH as in the example at the end of this section
curl -s -X POST "$BASE/notifiers" -b "$AUTH" \
  -H 'X-RelayPort-Console: 1' -H 'Content-Type: application/json' \
  -d '{"type": "google_sheet", "name": "Journal", "enabled": true, "relays": null,
       "settings": {"connectionId": "...", "fileId": "...", "sheetId": 0, "keepUnsentDays": 7,
                    "saveLastCodeError": true,
                    "sandboxCode": "const { trade } = $context; return [trade.timestamp, trade.symbol, trade.volume]"}}'
```

### API

The UI is a client of this API; you can call it directly. All routes are under `/console/api`. Errors are `{"error": "..."}`; validation errors add `"fields": {"settings.url": "..."}` keyed by field path.

| Method   | Path                                        | Purpose                                                                                                                                                      |
| -------- | ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `POST`   | `/session`                                  | Log in (`{"signInName": "admin", "password": "..."}`)                                                                                                        |
| `GET`    | `/session`                                  | Current session: its expiry and the id of its user (`userId`)                                                                                                |
| `DELETE` | `/session`                                  | Log out                                                                                                                                                      |
| `GET`    | `/notifiers`                                | List notifiers, their delivery summaries, and the types that can be added (`availableTypes`)                                                                 |
| `POST`   | `/notifiers`                                | Create a notifier                                                                                                                                            |
| `GET`    | `/notifiers/{id}`                           | Read one notifier                                                                                                                                            |
| `PATCH`  | `/notifiers/{id}`                           | Update a notifier (`type` is required, other omitted fields are kept)                                                                                        |
| `DELETE` | `/notifiers/{id}`                           | Delete a notifier                                                                                                                                            |
| `POST`   | `/notifiers/test`                           | Test delivery with the submitted, unsaved values                                                                                                             |
| `POST`   | `/notifiers/{id}/test`                      | Test delivery with the saved values; an optional body is applied as a patch for the test only                                                                |
| `POST`   | `/notifiers/{id}/try-waiting-trades`        | Try now the trades that wait for a Google Sheet notifier, and answer the notifier once the try shows, or after 10 seconds; `409` while a write is unanswered |
| `GET`    | `/relays`                                   | Relays this instance runs, each with its `id`, `broker` and `name`                                                                                           |
| `PATCH`  | `/relays/{id}`                              | Keep the relay's latest trades or not (`{"keepsLatestTrade": false}`); `false` deletes them                                                                  |
| `GET`    | `/sandbox-code/preview-trades`              | The latest trades of your relays, whether each relay keeps them, and the invented trades                                                                     |
| `POST`   | `/sandbox-code/preview`                     | Run unsaved code on them (`{"sandboxCode": "...", "relays": null}`)                                                                                          |
| `POST`   | `/google/sign-in`                           | Start a Google sign-in: returns the `address` to open, its `attemptId` and its `expiresAt`                                                                   |
| `POST`   | `/google/sign-in/complete`                  | Finish it with the `state`, `code` and `fileId` Google returned                                                                                              |
| `GET`    | `/google/connections`                       | The Google accounts you connected, each with the `notifiers` that write with it                                                                              |
| `DELETE` | `/google/connections/{id}`                  | Disconnect one                                                                                                                                               |
| `GET`    | `/google/files`                             | The Google Sheets your accounts gave RelayPort, by account, with an `error` for an account that failed                                                       |
| `POST`   | `/google/connections/{id}/files/get-sheets` | Check a Google Sheet (`{"fileId": "..."}`) and list its sheets                                                                                               |

**A name is used once per type.** `POST /notifiers` and a `PATCH` that changes the name answer `400` with a field error on `name` when another of your notifiers of the same type has that name, whatever its capitals. A webhook and a Google Sheet notifier can share a name.

**A patch names the notifier's type.** The body of `PATCH /notifiers/{id}`, and the optional body of `POST /notifiers/{id}/test`, must hold its type (`"webhook"` or `"google_sheet"`): it says which fields the patch can have. It must be the stored type, which cannot change; a missing or different one is a `400` with a `type` field error.

**Secrets are write-only.** Responses never contain a secret — only `{"isSet": true, "hint": "ab12"}` (the last four characters, and only for secrets of 16+ characters). On `PATCH`, an omitted secret is kept, a string replaces it, and an explicit `null` clears it (the signing secret is required and cannot be cleared).

**`deliverySummaries`** maps a notifier id to `{"lastState": "delivered"|"retrying"|"failed"|null, "lastAt": "<ISO-8601 UTC>"|null, "retryingCount": 0, "notDeliveredLast24hCount": 0}`. `notDeliveredLast24hCount` counts the deliveries the relay gave up on (the trades are marked processed and the notifier never accepted them); a failure the relay is still going to send again is not counted. A notifier with no recorded delivery has no entry. A delivery that waits in the [trade queue](#the-trade-queue) counts in `retryingCount`, and as `retrying`, once an attempt to write it has failed; before that it is not counted. The whole field is `null` when the deliveries db could not be read.

**`availableTypes`** holds `"google_sheet"` only while a Google client is set. A notifier of a type that is not in it stays in the list.

**A Google sign-in** starts with `{"purpose": "choose_spreadsheet"}`, optionally with the `connectionId` of the account to propose first, or with `{"purpose": "reconnect", "connectionId": "..."}`. Reconnecting needs no `fileId`: the relay checks the file of every notifier of the account. The `state` that Google returns starts with the `attemptId`, which is not a secret: a page uses it to recognise its own sign-in. An answer about Google is never cached, and never holds a token.

**A test delivery** is a real, signed request to the destination, sent once with no retries and no alert email. Its payload has the normal shape with `"data": []` and one entry in `errors` saying it is a test, so a receiver that books trades has nothing to book. A Google Sheet gets one row with a text that says so. A user has one test of a webhook at a time: a second one while the first waits for its receiver gets `429`. Otherwise the response is always `200` with `{"ok": true|false, "detail": "...", "durationMs": 21}`.

### Example

```bash
BASE=https://trade.example.com/console/api   # local stack: http://localhost:15001/console/api

# Log in. The cookie is Secure, so pass it explicitly (curl will not send it over plain HTTP).
TOKEN=$(curl -si -X POST "$BASE/session" \
  -H 'X-RelayPort-Console: 1' -H 'Content-Type: application/json' \
  -d "{\"signInName\": \"admin\", \"password\": \"$CONSOLE_PASSWORD\"}" \
  | sed -n 's/^[Ss]et-[Cc]ookie: relayport_console_session=\([^;]*\).*/\1/p')
AUTH="relayport_console_session=$TOKEN"

curl -s "$BASE/notifiers" -b "$AUTH"

curl -s -X POST "$BASE/notifiers" -b "$AUTH" \
  -H 'X-RelayPort-Console: 1' -H 'Content-Type: application/json' -d '{
    "type": "webhook",
    "name": "Prod hook",
    "enabled": true,
    "relays": null,
    "settings": {"url": "https://example.com/webhook"},
    "secrets": {"secret": "your_hmac_secret_key"}
  }'
```

`relays` is `null` for all relays, or a list of relay ids such as `["ibkr"]`: the `id` values that `GET /relays` returns. For a relay listed in `RELAYS` the id is its name. An id that is not a relay of this instance is refused with a `relays.0` field error. Webhook `settings` also accept an optional `headerName`, whose value goes in `secrets.headerValue`.

### Deployment

The UI is a React app in `services/console_ui/`. **The droplet never builds it**: `make sync LOCAL_FILES=1` and `make deploy` build the bundle on your machine (`npm ci` + `npm run build`, as the last pre-deploy check) and ship only `services/console_ui/dist/`, which the `console` image copies in. The bundle is built and shipped on every such deploy, whether or not the console is enabled.

Caddy routes `/console/api/*` to the `relays` service and the rest of `/console/*` to the `console` container (`infra/caddy/sites/console.caddy`).

### Developing the UI

```bash
make dev   # local stack + backend restart on change + UI with hot reload; Ctrl-C stops it
```

Then open `http://localhost:5173/console/` and sign in with the user name `admin` and the `CONSOLE_PASSWORD` from `.env.local` (`local-console-password` unless you changed it).

`make dev` runs three things in one terminal:

- **The local stack** (`make local-up`: `relays`, `market_data`, `user_code_sandbox`, and `debug` while `DEBUG_WEBHOOK_PATH` is set), which reads [`.env.local`](#envlocal--local-stack-never-pushed) and none of your other env files. The first run creates it from `env_examples/env.local`: console on (with its own encryption key in `.secrets.local/`) and empty, **no relay connected** (no broker account is polled), no notifier, alert emails off — starting it touches nothing real. One relay is loaded without its broker adapter so that [fake fills](#trying-notifiers-with-fake-fills) have somewhere to go. To connect a broker, name it in `RELAYS` and copy its variables from `.env.relays`, and remove `FAKE_FILL_RELAYS` when it names the same relay, or the `relays` container exits at startup. The notifiers you add send to their real destinations; set `DEBUG_WEBHOOK_PATH` to send everything to the local debug inbox (`http://localhost:15003/debug/webhook/local-dev`) instead.
- **`docker compose watch`**, which restarts a service a few seconds after one of its Python files changes (test files are ignored). Read the server's output with `make logs ENV=local`.
- **The Vite dev server**, with hot reload, proxying `/console/api` to the local `relays` container.

Ctrl-C stops all three; the stack is left running only if it was already up before `make dev`.

To run the UI alone against another backend, use `make console-dev API=<backend URL>` — for example the E2E stack: `make e2e-up`, then `make console-dev API=http://localhost:15011` (password `test-console-password`). Without `API` it targets the local stack on `http://localhost:15001`.

| Command                  | What it does                                                                                             |
| ------------------------ | -------------------------------------------------------------------------------------------------------- |
| `make dev`               | Local stack + backend restart on change + UI with hot reload                                             |
| `make console-dev`       | Dev server with hot reload (`API=<backend URL>`)                                                         |
| `make console-test`      | Unit tests (Vitest) — also run by `make test`                                                            |
| `make console-typecheck` | `tsc` — also run by `make typecheck`                                                                     |
| `make console-lint`      | Prettier (rewrites files), then ESLint — also run by `make lint`                                         |
| `make markdown-format`   | Prettier on every Markdown file outside the two Node projects (rewrites files) — also run by `make lint` |
| `make console-build`     | Build the bundle into `services/console_ui/dist/`                                                        |

The API types the UI uses are generated from the backend's Pydantic models (`make types`), so a contract change that the UI does not follow fails `make typecheck`.

## IBKR Setup

Before deploying, create an Activity Flex Query in IBKR Client Portal:

1. Log in to [Client Portal](https://portal.interactivebrokers.com)
2. Go to **Reporting** → **Flex Queries**
3. Under **Activity Flex Query**, click **+** to create a new query
4. Set **Period** to **Last 7 Days** (covers missed fills if the droplet was down)
5. In **Sections**, enable **Trades** and select the execution fields you want
6. Set **Format** to **XML**
7. Set the **Date Format** to **`yyyyMMdd`**, the **Time Format** to **`HHmmss`**, and the **Date/Time Separator** to **`;` (semi-colon)** — these are the only values the parser supports. Any other combination will cause fill rows to be skipped with a timestamp parse error.
8. Save and note the **Query ID** (use as `IBKR_FLEX_QUERY_ID` in `.env.relays`)
9. Go to **Flex Web Service Configuration** → enable and get the **Current Token** (use as `IBKR_FLEX_TOKEN` in `.env.relays`)

### IBKR polling (Flex Web Service)

The IBKR poller calls the Flex Web Service at the configured interval (default: 600s). Override with `IBKR_POLL_INTERVAL` in `.env.relays`.

> **Rate limit:** IBKR enforces a limit of **10 requests per minute per token** (and 1 per second), per [Flex Web Service error code 1018](https://www.ibkrguides.com/orgportal/performanceandstatements/flex3error.htm). The limit is scoped to the _token_, so multiple query IDs (e.g. `_2` suffixed pollers) share the same budget. Hitting it returns `ErrorCode 1018 — Too many requests`. The technical floor is ~6 seconds, but Flex report generation is slow (5–30 s typical), retries need headroom, and there's no benefit to polling faster than the broker generates data. We recommend `IBKR_POLL_INTERVAL` (or `POLL_INTERVAL`) at **420 seconds (7 minutes) minimum**; the default of 600 s (10 min) is a comfortable margin.

> **Flex times carry no timezone — `IBKR_ACCOUNT_TIMEZONE` is required.** Flex writes execution times like `20261013;100838`, the Flex query settings offer no timezone option, and IBKR does not document which zone it uses. A wrong value shifts every fill the poller delivers by hours, so the relay refuses to start when Flex polling is configured without it. See [Verifying `IBKR_ACCOUNT_TIMEZONE`](#verifying-ibkr_account_timezone).

#### Verifying `IBKR_ACCOUNT_TIMEZONE`

**What is known.** On the one account verified so far (US-listed instruments: stocks and options across 26 US venues, plus `IDEALFX`), Flex reported US Eastern time — `America/New_York` — on every exchange. The same executions delivered live by the bridge in UTC appeared exactly 4 hours earlier in Flex in October (EDT, UTC−4), including a CBOE option fill, which rules out exchange-local time (Chicago is UTC−5 in October). A year of that account's history agrees: the earliest ARCA fill is 04:00 (the US pre-market open) and assignments/expirations are booked at 16:20. Accounts held with other IBKR entities or trading other markets may differ — verify yours.

**Automatic check.** With the listener enabled, every poll compares the poller's time for each execution with the listener's (which carries a real UTC offset). If they differ by more than 5 minutes, the relay logs:

```
Timestamp mismatch: 3 of 3 fill(s) the listener also delivered are -4.00 h off on this poller (median) — its broker timestamps are probably read in the wrong timezone; check IBKR_ACCOUNT_TIMEZONE
```

The offset tells you how far off the setting is: `-4.00 h` with `UTC` configured means the Flex zone is UTC−4 on those dates.

**Manual check** (no listener needed):

1. Pick one recent execution and note its exact time in TWS or Client Portal (shown in the zone your TWS/Client Portal is set to — convert it to UTC).
2. Run `make ibkr-flex-dump F=/tmp/flex.xml` and find the same execution's `dateTime` (e.g. `20261013;100838`). Delete the file afterwards — it contains account data.
3. The difference is your Flex zone's UTC offset on that date. Pick the IANA zone with that offset _and_ its daylight-saving rule (e.g. UTC−4 in summer and UTC−5 in winter is `America/New_York`); checking one execution from each season confirms the rule.

> **Errors that need action.** Flex errors no retry can fix send an immediate "needs action" [outage alert](#operational-alerts) and pause the poller for 2 hours between attempts: `1010` legacy query, `1011` inactive service account, `1012` token expired, `1013` IP restriction, `1014` invalid query, `1015` invalid token, `1016` invalid account, and `1025` _Too many failed attempts_. The last is undocumented by IBKR: in production it appeared after ~10 consecutive failures and lasted ~2 hours, and the first failure after it lapsed re-armed it — so an expired token re-locks the query every 2 hours until replaced. If a new token still returns `1025`, the lock armed by the old token has not lapsed yet; wait it out before concluding the new token is bad. Flex tokens expire — renew yours before its expiry date.

> **Why Activity instead of Trade Confirmation?** Trade Confirmation queries are locked to "Today" only. Activity queries support a configurable lookback period, so if the droplet is offline for a few days the first poll after restart will catch all missed fills. The SQLite dedup prevents double-sending.

### IBKR real-time listener

The IBKR relay includes an optional real-time listener that subscribes to [ibkr_bridge](https://github.com/tradegist/ibkr_bridge)'s WebSocket event stream for near-instant fill delivery — complementing the Flex poller (which runs every 10 minutes by default).

> **Prerequisite:** A running [ibkr_bridge](https://github.com/tradegist/ibkr_bridge) instance is required. The listener authenticates via the bridge's `API_TOKEN`.

#### Enabling the listener

Add the following to `.env`:

```env
LISTENER_ENABLED=true
```

And set the bridge connection vars in `.env.relays`:

```env
IBKR_BRIDGE_WS_URL=ws://bridge:5000/ibkr/ws/events   # container-to-container (same Docker network)
# IBKR_BRIDGE_WS_URL=wss://trade.example.com/ibkr/ws/events  # cross-droplet (TLS)
IBKR_BRIDGE_API_TOKEN=your_bridge_api_token              # must match bridge's API_TOKEN
# IBKR_BRIDGE_HEALTH_URL=https://trade.example.com/ibkr/health  # cross-droplet only — default derives http://bridge:5000/health
```

Then run `make sync` to push the config and restart the `relays` container.

#### Event types

The listener processes two event types from the bridge stream:

| Event                   | Default     | Description                                                                                                                                                                                                       |
| ----------------------- | ----------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `commissionReportEvent` | **enabled** | Fired after commission is confirmed — contains the final fill with fee data. This is the primary fill event.                                                                                                      |
| `execDetailsEvent`      | disabled    | Fired immediately on execution — no commission data yet. Enable with `IBKR_LISTENER_EXEC_EVENTS_ENABLED=true` for sub-second latency at the cost of 2× webhook volume (one preliminary + one confirmed per fill). |

#### Operational notes

- **Dedup is shared with the Flex poller.** Both the listener and the Flex poller write to the same SQLite dedup database. A fill delivered by the listener will be silently skipped if the Flex poller later sees the same `execId`, and vice versa. Combo-leg executions — whose TWS execId carries an extra 5th segment that Flex omits — are reconciled through dedup aliases: the listener marks and checks the 4-segment Flex form alongside the real ID, in both directions.
- **Option assignments, exercises, and expiries are deduped by economic key.** IBKR books these outside normal execution flow, so the two paths report them with completely different identifiers (Flex has no `ibExecID` for them; the bridge reports them via an overnight reconcile). The relay reconciles the two reports on an account-scoped economic key (contract, side, quantity, price) within an 18-hour window, so the consumer receives **one** webhook. Two caveats: (1) your Flex query must include the `transactionType` column (and ideally `notes`/`code`) — without it these fills cannot be classified and both webhooks are sent; (2) whichever path reports first wins — when that is the bridge, the surviving webhook carries the reconcile timestamp (typically ~3 AM the next day) and `fee=0` rather than the true assignment time. Requires an ibkr_bridge version that sets the `isBookTrade` envelope field; older bridges simply keep today's duplicate behavior.
- **Auto-reconnect with backoff.** On disconnect or error the listener waits (starting at 5 s, up to 5 min) and reconnects automatically. The last seen sequence number and the bridge's `bridgeId` are sent on reconnect (and persisted across relay restarts), so the bridge replays exactly the events the relay missed — or, if the bridge itself restarted (new `bridgeId`, sequence numbers restarted at 1), everything the new bridge process has emitted. Requires an ibkr_bridge version that sends `bridgeId`; with an older bridge only the sequence number is used.
- **Stale-fill guard.** Fills whose execution time is more than `LISTENER_MAX_FILL_AGE_HOURS` (default 24) in the past are dropped and alerted instead of being sent — checked when they arrive and again right before every send. A WS replay of old fills therefore never reaches your webhook as new trades. Missed fills older than the limit are still delivered by the Flex poller.
- **IB Gateway health is probed every minute.** When the Gateway logs out (its nightly restart, or the weekly re-login waiting on a 2FA approval), the bridge stays reachable and the relay's WebSocket stays open — only a single `disconnected` event is sent. The listener therefore polls the bridge's `GET /health` and, once the Gateway has been disconnected for `OUTAGE_ALERT_MINUTES`, emails an [outage alert](#operational-alerts). Fills executed during the outage are recovered by the Flex poller (within its lookback period) — a valid Flex token is what makes that backstop work.
- **Failed sends are retried, never parked.** A send that fails with 5xx / timeout / network error is retried after each delay in `LISTENER_RETRY_DELAYS_S` (default 1, 5 and 15 minutes). A 4xx from every notifier, or a failure after the last retry, drops the fills and sends an alert listing them — nothing waits in memory for the next reconnect.
- **Debounce (optional).** Set `LISTENER_DEBOUNCE_MS` (milliseconds, default `0`) to buffer rapid partial fills before dispatching a single batched webhook. Useful when a large order fills in many small lots within a short window.

#### Disabling the listener

Remove or comment out `LISTENER_ENABLED` (or set it to `false`) and run `make sync`. The listener task is not started on the next container restart.

## Kraken Setup

To add Kraken as a relay:

1. Create API credentials at [Kraken](https://www.kraken.com/) under **Settings** > **API**
2. Required permissions: **Query Funds**, **Query Open Orders & Trades**, **Query Closed Orders & Trades**, **Access WebSockets API**
3. Add to `.env`:
   ```env
   RELAYS=kraken              # or RELAYS=ibkr,kraken for both
   ```
4. Add to `.env.relays`:
   ```env
   KRAKEN_API_KEY=your_api_key
   KRAKEN_API_SECRET=your_base64_encoded_secret
   ```
5. Run `make sync` to push config and restart.

### Kraken polling

The Kraken poller calls the `TradesHistory` REST endpoint at the configured interval (default: 600s). Override with `KRAKEN_POLL_INTERVAL` in `.env.relays`.

> **Errors that need action.** Kraken errors no retry can fix send an immediate "needs action" [outage alert](#operational-alerts) and pause the poller for 2 hours between attempts: `EAPI:Invalid key`, `EAPI:Invalid signature`, `EGeneral:Permission denied` (the key lacks _Query Closed Orders & Trades_ / _Query Funds_), `EAccount:Invalid permissions`, `EAuth:Account temporary disabled`, `EAuth:Account unconfirmed`, `EGeneral:Temporary lockout` (repeated invalid-key requests), and `EGeneral:Invalid arguments` / `ETrade:Invalid request` (a malformed request — please report it). Maintenance (`EService:*`), internal errors, rate limits and `EAPI:Invalid nonce` are treated as transient and alert after `OUTAGE_ALERT_MINUTES`. The listener stops on the credential errors in that list instead of reconnecting.

### Kraken real-time listener

Enable the WebSocket v2 listener for near-instant fill delivery:

```env
# .env.relays
KRAKEN_LISTENER_ENABLED=true
```

The listener connects to `wss://ws-auth.kraken.com/v2`, subscribes to the `executions` channel, and pushes fills to your webhook as they execute. No external bridge required — Kraken's native WS API is used directly.

#### Order-complete early flush

Kraken stamps each execution event with the order's lifecycle state. When a fill arrives carrying `order_status == "filled"`, the listener flushes that order's debounce buffer immediately instead of waiting for `KRAKEN_LISTENER_DEBOUNCE_MS` to elapse. The debounce window only matters when an order is still receiving partial fills — once the order is fully done, the trade webhook ships within milliseconds.

#### Fees on the listener vs. the poller

Kraken's WS v2 executions channel **does not reliably include fees in real time** — `fee_usd_equiv` is often `0` at the moment of the fill event regardless of whether the order matched a single counter-party or several, and Kraken does not document a settlement timing. The REST `TradesHistory` endpoint (used by the poller) returns the fee once the trade has settled.

Practical consequences when both `KRAKEN_LISTENER_ENABLED=true` and `KRAKEN_POLLER_ENABLED=true`:

- **Listener fee is best-effort.** Whether the listener's webhook carries a non-zero fee depends on Kraken's internal timing — assume it doesn't.
- **Single-match fills** (one client order matched against a single counter-party): the WS `exec_id` equals the REST `txid`, so the poller's later attempt is silently deduped against the listener's exec_id. The consumer receives **one** webhook, from the listener, typically with `fee=0`.
- **Multi-match fills** (one client order matched against several counter-parties): the WS emits one event per match while REST returns a single consolidated trade under a brand-new `txid` that does not match any listener exec_id. The **order-level dedup** suppresses this REST-side duplicate, so again the consumer receives **one** webhook, from the listener, typically with `fee=0`.
- **Poller-only** (set `KRAKEN_LISTENER_ENABLED=false`): the trade arrives within `KRAKEN_POLL_INTERVAL` of the fill, always with fees. Setting `KRAKEN_POLL_INTERVAL=60` (or similar) is a reasonable middle ground when fees are critical and ~1-minute latency is acceptable.

In short: enabling the listener trades fee accuracy for latency. If your consumer needs fees, run poller-only with a shorter `KRAKEN_POLL_INTERVAL`.

The "one webhook" outcomes above describe successful deliveries. While the listener's webhook is still in flight (nothing is marked until it succeeds), the poller defers that order's fills to its next cycle via an in-process in-flight registry rather than double-sending. If a delivery fails or times out, at-least-once semantics apply — see [Delivery semantics](#delivery-semantics).

### Webhook payload example (Kraken)

```json
{
  "broker": "kraken",
  "relayId": "kraken",
  "type": "trades",
  "deliveryId": "5b0d77e4c2a1f938",
  "data": [
    {
      "orderId": "OXXXXX-XXXXX-XXXXXX",
      "symbol": "XETHZUSD",
      "assetClass": "crypto",
      "side": "buy",
      "orderType": "limit",
      "price": 2450.5,
      "volume": 0.5,
      "cost": -1225.25,
      "fee": 0.32,
      "fillCount": 1,
      "execIds": ["TID-XXXXX-XXXXX"],
      "timestamp": "2026-04-12T15:30:00Z",
      "source": "rest_poll",
      "raw": { "txid": "TID-XXXXX-XXXXX", "pair": "XETHZUSD", "...": "..." }
    }
  ],
  "errors": []
}
```

## On-Demand Poll

Trigger an immediate poll without waiting for the next interval:

```bash
make poll
```

Additional flags:

```bash
make poll RELAY=ibkr IDX=2    # second account
make poll V=1                 # verbose — stream container logs alongside poll
make poll REPLAY=3            # resend 3 trades even if already processed (for testing)
make poll REPLAY=5 V=1        # combine flags
```

Or use the CLI directly:

```bash
python3 -m cli poll ibkr 1          # normal (HTTP)
python3 -m cli poll ibkr 1 -v       # verbose (stream logs)
python3 -m cli poll ibkr 1 --replay 3  # resend 3 trades
```

You can also call the endpoint directly with `curl`:

```bash
source .env && curl -s -X POST "https://${SITE_DOMAIN}/relays/ibkr/poll/1" \
  -H "Authorization: Bearer ${API_TOKEN}" \
  | python3 -m json.tool
```

## Watermark Management

The relay uses a timestamp watermark per poller to skip fills already seen in previous cycles. In normal operation this is fully automatic. Use `watermark-reset` to fast-forward the watermark to the current time so the next poll skips any older backlog and starts fresh from new fills only. This is useful when you intentionally want to discard a backlog — for example, after a long outage when you only care about new activity going forward.

```bash
make watermark-reset              # set watermark to now for all relays
make watermark-reset RELAY=ibkr  # set watermark to now for ibkr only
make watermark-reset ENV=local    # target the local Docker stack
```

Or use the CLI directly:

```bash
python3 -m cli watermark-reset                       # all relays
python3 -m cli watermark-reset --relay ibkr          # single relay
python3 -m cli watermark-reset --relay ibkr kraken   # multiple relays
```

The command resets watermark keys already present in the metadata DB for the given relay(s) to `int(time.time())`. If a relay has no watermark rows yet, it initializes the default poller watermark for that relay. Poller indices that have never written metadata yet (for example, a multi-account `_2` poller before its first successful poll) are not discovered by this command until they have run at least once. After the reset, the next poll cycle will only process fills timestamped at or after that moment for the pollers whose watermark keys were reset.

> **Note:** The dedup layer is not cleared by this command — fills already marked as processed are still skipped. To also clear dedup state use `make reset-db` (drops both tables) or `make poll REPLAY=N` to resend the last N fills regardless of dedup state.

## Pause & Resume

To stop billing for the droplet without losing state:

```bash
# Snapshot the droplet, unassign the reserved IP, delete the droplet
make pause

# Later — recreate the droplet from the snapshot and reassign the IP
make resume
```

`make resume` also sends your current `.env` and `.env.relays`, so settings you changed during the pause apply when the services start. If it fails after it created the droplet, do not run it again: that would create a second one.

With the [web console](#web-console) enabled, the snapshot contains the encryption key together with the data it protects. `make resume` compares that key with the one on your machine, like `make sync`.

**Costs while paused:**

- Droplet: **$0** (deleted)
- Snapshot: ~$0.06/GB/month (~$0.05/month for a fresh 25GB disk)
- Reserved IP: **$5/month** while unassigned (free when assigned to a droplet)

## SSH Access

```bash
make ssh
```

## Live Logs

Stream relay logs in real-time (useful for checking fill deliveries):

```bash
make logs                    # droplet (default: relays)
make logs S=debug            # debug inbox logs
```

Targets the droplet by default. Set `DEFAULT_CLI_ENV=local` in `.env.droplet` (or pass `ENV=local`) to stream from the local stack instead:

```bash
make logs ENV=local          # local relays
make logs S=debug ENV=local  # local debug inbox
```

Each container keeps at most five log files of 10 MB (`x-log-limits` in `docker-compose.yml`), and the debug inbox 10 kB, so the logs reach back only that far and cannot fill the disk, which also holds the databases. A limit applies when a container is created: from the next deploy.

## Post-Deploy Sanity Check

After `make sync LOCAL_FILES=1` and `make deploy`, the CLI runs a best-effort sanity check that SSHes into the droplet, captures `docker compose ps` and recent logs (`docker compose logs --since 5m --tail 100` — `--tail` is per service, total capped at 50,000 characters before sending), then pipes the captured text via stdin to the local `claude` CLI for summarization into a one-line `[GREEN|YELLOW|RED]` verdict. Claude runs as a pure text summarizer (no tool access) — SSH/docker invocation happens from Python, so there's no agent-driven shell execution.

The check is best-effort: missing `claude` binary, SSH failure, network/auth/rate-limit errors, or a 60s timeout each produce a one-line warning and never abort the deploy. Opt out via `SKIP_POST_DEPLOY_CHECK=1`, `--skip-post-check`, or `make sync SKIP_POST_CHECK=1` / `make deploy SKIP_POST_CHECK=1`.

Run on demand without syncing — **ignores both opt-outs** since you explicitly invoked it:

```bash
make sanity-check-deployment
```

## Security

- Firewall restricts SSH (22) to the deployer's IP only
- HTTP/HTTPS open (Caddy auto-redirects HTTP → HTTPS, and tells browsers to use HTTPS only for a year: `Strict-Transport-Security`, for the site's host only)
- The two API tokens and the path of the debug inbox must have 32 characters or more: `make sync` and `make deploy` refuse shorter ones
- The answers of the services do not say what runs them (no `Server` header through Caddy)
- Every container's log has a size limit, and every image is named by its version and digest
- Webhook payloads are HMAC-SHA256 signed
- A webhook's receiver has 40 seconds for the whole exchange, and at most 64 KB of an error answer are read
- Web console (opt-in): password login, server-side sessions, throttled logins, secrets that are write-only and encrypted at rest, and a UI served with a strict Content-Security-Policy (no third-party origins)
- Code that users write runs in a container of its own, without network, secrets or a writable disk
- No credentials stored in the repository

## Current Status

- [x] Terraform infrastructure (droplet, firewall, SSH key)
- [x] Docker Compose orchestration (3 containers)
- [x] Multi-relay registry pattern (IBKR, Kraken)
- [x] Flex poller with SQLite dedup + webhook delivery
- [x] On-demand poll endpoint (`make poll` / HTTP API)
- [x] Deploy/destroy/pause/resume scripts
- [x] Dry-run mode (log payloads when no webhook URL)
- [x] Webhook endpoint (HMAC-SHA256 signed, batched payloads)
- [x] Pluggable notification backends (currently: webhook)
- [x] HTTPS via Caddy + Let's Encrypt
- [x] Makefile CLI (`make deploy`, `make poll`, etc.)
- [x] Unified Flex XML parsing (Activity + Trade Confirmation)
- [x] TypeScript type definitions (`@tradegist/relayport-types`, not yet published)
- [x] Python type definitions (`relayport-types`, not yet published)
- [x] Market data service (dividend lookup via Yahoo Finance)
- [x] Multi-account support within each relay (`_2` suffix)
- [x] Debug webhook inbox (`DEBUG_WEBHOOK_PATH`)
- [x] Real-time listener (ibkr_bridge WebSocket)
- [x] Env file split (`.env` + `.env.droplet` + `.env.relays`)
- [ ] Health monitoring / alerting
- [x] Web console — manage notifiers from a web UI, behind `WEB_CONSOLE_ENABLED` ([plan](docs/console-plan.md))
- [x] Google Sheet notifier — one row per trade, with columns the user writes in JavaScript
- [ ] Web console — delivery history, trades, alerts and relays
- [x] Kraken crypto exchange adapter (REST poller + WS v2 listener)
- [ ] Additional broker adapters

## Contributing

Developer and contributor documentation — testing, full commands reference, project structure, type regeneration, and broker-adapter internals (including the Flex XML parser and IBKR ID reference) — lives in [CONTRIBUTING.md](CONTRIBUTING.md).
