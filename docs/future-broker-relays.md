# Future Broker Relays

Candidate brokers to add as relay implementations alongside IBKR.

## Top Picks

### Alpaca

- Commission-free, REST + WebSocket, very developer-friendly
- Popular in algo-trading communities
- **Free paper-trading account** — no funding required, full API access with simulated money
- Best option for development without any commitment

### Tradier

- Built API-first, simple REST API, reasonable pricing
- Good for options too
- **Sandbox environment** available — sign up for API key, no funded account needed
- Market data in sandbox is delayed/simulated

### Tastytrade (formerly Tastyworks)

- Official API recently released, strong options-focused community
- Account creation required for API credentials (may require identity verification)
- Sandbox/cert environment available

### Charles Schwab (incl. thinkorswim, ex-TD Ameritrade)

Large US retail base and heavy options usage. The TD Ameritrade API was shut down; the
replacement is the **Schwab Trader API** (`developer.schwab.com`). thinkorswim is Schwab's
platform, so the same API covers those accounts.

Not verified against Schwab's official docs or a live account. Sources are community SDKs
(`schwab-py`, `@sudowealth/schwab-api`, `schwab-sdk`) and recollection; confirm each point on the
developer portal before building.

- **Access**: each user registers their own app under "Trader API - Individual" on the developer
  portal and waits for approval (reported as a few days). There is no shared app for a self-hosted
  relay, so this is per-user setup, like the IBKR Flex token.
- **Auth**: OAuth2 authorization code flow with an HTTPS callback URL. Access token lasts 30
  minutes; the refresh token lasts **7 days** and cannot be extended, after which the user must
  log in through the browser again.
  - **Main obstacle for a headless relay**: a weekly manual re-login. The relay needs a small
    callback endpoint (needs the domain + HTTPS setup) and a "re-auth required" notification, or
    polling silently stops.
- **Base URL**: `https://api.schwabapi.com/trader/v1`
- **Accounts**: endpoints take an encrypted account hash, not the plain account number
  (`GET /accounts/accountNumbers` maps one to the other).
- **Fills (polling)**: `GET /accounts/{accountHash}/transactions` with `types=TRADE` and a
  start/end date. Orders are at `GET /accounts/{accountHash}/orders`.
- **Fills (push)**: the streaming WebSocket has an account-activity service that reports order
  fills (recalled, unverified). Would avoid polling but needs a persistent connection.
- **Options**: orders carry a leg collection, so multi-leg orders are grouped at the order level;
  transactions report each leg separately with open/close position effect (recalled, unverified).
- **Rate limit**: 120 requests/minute is the figure community SDKs use; not confirmed as a
  Schwab-published limit.
- **Sandbox**: none known. thinkorswim paperMoney is not reachable through the API, so testing
  needs a real account (read-only calls are enough for a relay).
- **Dedup key**: transactions have an activity/transaction id; check it is stable across calls
  before using it for `execIds`.

### Saxo Bank

- OpenAPI, covers global markets (equities, FX, CFDs), big in Europe
- **Developer Portal** with simulation environment (no live account needed)
- Onboarding can be slower — they review applications

## Other Candidates

| Broker                 | Notes                                                               |
| ---------------------- | ------------------------------------------------------------------- |
| E\*TRADE               | Mature OAuth-based API                                              |
| TradeStation           | Full REST API, equities/futures/options                             |
| OANDA                  | FX-focused, clean REST API                                          |
| IG Group               | REST + streaming, CFDs/spread betting, large international presence |

## Crypto Exchanges (also considered)

- Binance
- Kraken
- Coinbase

---

Also from a convo with an agent:
Robinhood (Thinkorswim is covered by the Schwab section above)
