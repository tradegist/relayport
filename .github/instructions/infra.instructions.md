---
applyTo: "infra/**,docker-compose*.yml"
---

# `infra/` — Infrastructure backbone

Caddy reverse proxy + shared-deploy plumbing. No business logic.

For the new-routed-service checklist, see the `add-caddy-route` skill in `.claude/skills/`.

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

## Caddy Snippet Structure

```
infra/caddy/
  Caddyfile              # Shell: imports from sites/ and shared dirs
  sites/
    relayport.caddy      # /relays/* → relays:8000
    debug.caddy          # /debug/webhook/* → debug:9000
    market_data.caddy    # /v1/market-data/* → market_data:8001
    console.caddy        # /console/api/* → relays:8000, /console/* → console:80
```

The Caddyfile composes routing from snippet files via `import` directives. Each project writes one snippet. Routes must be prefixed to avoid collisions.

- **Two upstreams under one prefix rely on Caddy's ordering, not on file order.** `console.caddy` routes `/console/api/*` to `relays` and `/console/*` to the `console` container. Caddy sorts `handle` blocks by path specificity (longest first), so the API route wins wherever the snippet is imported. Keep both as `handle <path>` blocks with a path matcher: a named matcher or a `route` block opts out of that sorting.
- **A directive outside a `handle` block is not checked by `_validate_site_snippet_routes`** (it only reads `handle` paths). `console.caddy` has one — `redir /console /console/` — and it must stay scoped to the project's own prefix.
- **The console's API answers are not compressed (MANDATORY).** The `console` container compresses the static files it serves, and no file under `infra/caddy/` has an `encode`: `cli/test_caddy_config.py` fails when one does. `GET /console/api/notifiers` holds the full address of each webhook, which often contains a token, next to the names of Google files and sheets, which anybody who shares the file can change. Whoever sees the size of a compressed answer can then guess the address letter by letter (the BREACH attack). Compress an API answer only when it holds no secret.
- **The site block sets `Strict-Transport-Security` and removes `Server` (MANDATORY)**, with two `header` directives at its top; `cli/test_caddy_config.py` fails when either is missing. Keep them as two directives: a deletion makes Caddy apply the whole directive only when the answer is written, and an error that Caddy answers itself (an upstream that is down) then goes out without the first header. No `includeSubDomains` and no `preload`: other projects can be served under the parent domain. They do not apply to the site blocks imported from `shared-domains/`, nor in shared mode, where the host project's Caddy answers: its Caddyfile needs the two lines by hand. Caddy's own answers still say `Server: Caddy`, without a version.
- **Every service of `docker-compose.yml` limits its log (MANDATORY)**: `logging: *log-limits`, or a block of its own as `debug` has. Docker's default keeps every line, a request from anyone writes one, and the disk also holds the databases. A new service needs the line, and no other compose file may set `logging`. `cli/test_container_logs.py` checks all three.
- **Verify a snippet change with a real Caddy**: the E2E stack has none. Mount `infra/caddy/Caddyfile` and `sites/` into the Caddy image that `docker-compose.yml` names, with `SITE_DOMAIN=http://localhost:<port>` and read the route order from `caddy adapt --config /etc/caddy/Caddyfile`.

## Logs hold no query and no referrer

Google sends people back to `/console/google/return` with a code in the address. The global `log` block of `infra/caddy/Caddyfile`, and the same block in `services/console_ui/Caddyfile`, replace the query of every logged address and drop the `Referer` header. Caddy logs both for a request that fails, even without an access log.

- **Keep the two blocks the same**, and keep the filter on any log added later: a `log` block inside a site has a format of its own and does not take the filter from the global one.
- **In shared mode the host project's Caddy handles the requests**, and a snippet cannot hold a global block: the filter must be copied into the host's Caddyfile by hand (README, "Google accounts").
- No unit test covers this: after a change, make a request with a query fail in a real Caddy (stop the upstream) and read its log.

## Shared mode deploys

Shared projects deploy snippets to `/opt/caddy-shared/sites/` on the droplet (not into the host project's directory). The host Caddy mounts both:

- `./infra/caddy/sites/` → `/etc/caddy/sites/` (host project's own routes)
- `/opt/caddy-shared/sites/` → `/etc/caddy/shared-sites/` (shared projects' routes)

During shared deploy, snippet files are **templated** — all `{$VAR}` placeholders are replaced with literal env var values from the shared project's `.env`. This avoids requiring the host Caddy container to have the shared project's env vars.

## Critical invariant: keep `route_prefixes` in sync

**When adding a new Caddy snippet (`infra/caddy/sites/*.caddy`), always update `route_prefixes` in `cli/__init__.py` in the same commit.** The CLI's `_validate_site_snippet_routes` checks every `handle` directive against `route_prefixes` during shared deploy — if a new snippet's prefix isn't listed, shared deployments abort.

The full checklist for a new routed service:

1. Add the `.caddy` snippet under `infra/caddy/sites/`.
2. Add the prefix to `route_prefixes` in `cli/__init__.py`.
3. Add the token to `required_env` in `cli/__init__.py` if the service has its own auth token.
4. Add the service alias to `service_map` in `cli/__init__.py`.
