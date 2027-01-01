.PHONY: deps setup deploy destroy pause resume sync sanity-check-deployment poll fake-fill fake-failing-days encryption-key test-webhook watermark-reset ibkr-flex-dump ibkr-flex-refresh types test typecheck lint markdown-format e2e e2e-up e2e-run e2e-down check-local-env local-up local-down dev logs stats ssh help user-code-sandbox-deps user-code-sandbox-lint user-code-sandbox-typecheck user-code-sandbox-test user-code-sandbox-attack console-deps console-lint console-typecheck console-test console-build console-dev

PROJECT = relayport
PYTHON ?= .venv/bin/python3
# Pin tool versions so `make types` is deterministic across machines/CI.
# Bumping these is an explicit, reviewable change.
JSON2TS_VERSION = 15.0.4
TYPESCRIPT_VERSION = 5.6.3
JSON2TS = npx --yes -p json-schema-to-typescript@$(JSON2TS_VERSION) json2ts
TSC = npx --yes -p typescript@$(TYPESCRIPT_VERSION) tsc
# Web console UI (React). Its npm scripts are wrapped by the console-* targets.
CONSOLE_DIR = services/console_ui
# npm rewrites this file on every install, so it is newer than the lockfile
# exactly when node_modules matches it.
CONSOLE_DEPS = $(CONSOLE_DIR)/node_modules/.package-lock.json
# User code sandbox (Node, QuickJS). Its npm scripts are wrapped by the user-code-sandbox-* targets.
USER_CODE_SANDBOX_DIR = services/user_code_sandbox
USER_CODE_SANDBOX_DEPS = $(USER_CODE_SANDBOX_DIR)/node_modules/.package-lock.json
E2E_ENV = .env.test
# SITE_DOMAIN / API_TOKEN / MD_API_TOKEN live in $(E2E_ENV) (see env_examples/env.test):
# the base compose ${VAR:?...} guards are satisfied via --env-file, so no inline exports.
E2E_COMPOSE = docker compose -f docker-compose.yml -f docker-compose.test.yml -p $(PROJECT)-test --env-file $(E2E_ENV)
E2E_COMPOSE_DOWN = docker compose -f docker-compose.yml -f docker-compose.test.yml -p $(PROJECT)-test --env-file $(E2E_ENV)
# The only env file of the local stack (see env_examples/env.local).
LOCAL_ENV = .env.local
# Encryption keys of the local and E2E stacks, created when missing (the rules
# are next to `encryption-key`). The droplet's is .secrets/encryption_key.
LOCAL_KEY = .secrets.local/encryption_key
E2E_KEY = .secrets.test/encryption_key
# --env-file is what Compose fills the ${VAR} of the compose files from (left out,
# it reads .env); the env_file entries in docker-compose.local.yml are what the
# containers get. The CLI's LOCAL_COMPOSE_COMMAND (cli/env_files.py) is the same
# command: change both.
LOCAL_COMPOSE = docker compose -f docker-compose.yml -f docker-compose.local.yml --env-file $(LOCAL_ENV)
# Sets $$env to the stack a target works on. DEFAULT_CLI_ENV is read in a
# subshell, so that nothing else of .env stays in the recipe's shell: Compose
# prefers an exported variable to its --env-file.
_RESOLVE_ENV = env="$(ENV)"; [ -n "$$env" ] || env="$$(for f in .env .env.droplet; do if [ -f "$$f" ]; then . "./$$f" >/dev/null 2>&1; fi; done; echo "$${CLI_ENV:-$${DEFAULT_CLI_ENV:-prod}}")"; case "$$env" in local|prod) ;; *) echo "Invalid ENV / CLI_ENV / DEFAULT_CLI_ENV '$$env': must be local or prod" >&2; exit 1 ;; esac;

define auto_debug_replicas
. ./$(LOCAL_ENV); if [ -n "$$(printf '%s' "$${DEBUG_WEBHOOK_PATH:-}" | tr -d '[:space:]')" ]; then export DEBUG_REPLICAS=$${DEBUG_REPLICAS:-1}; fi
endef

# Prints the local stack's URLs. Expects $(auto_debug_replicas) to have run in
# the same shell (it loads DEBUG_WEBHOOK_PATH).
define local_urls
echo ""; \
echo "  Relays:      http://localhost:15001/health"; \
echo "  Market data: http://localhost:15002/health  (token: MD_API_TOKEN in $(LOCAL_ENV))"; \
if [ -n "$$(printf '%s' "$${DEBUG_WEBHOOK_PATH:-}" | tr -d '[:space:]')" ]; then \
	echo "  Debug:       http://localhost:15003/debug/webhook/$$DEBUG_WEBHOOK_PATH"; \
fi
endef

help: ## Show available commands
	@grep -E '^[a-zA-Z0-9_-]+:.*##' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  make %-12s %s\n", $$1, $$2}'

PIP ?= $(dir $(PYTHON))pip
REQ_FILES = -r requirements-dev.txt -r services/relay_core/requirements.txt -r services/market_data/requirements.txt -r services/debug/requirements.txt

deps: ## Install Python dependencies
	$(PIP) install $(REQ_FILES)

setup: ## Create .venv and install all dependencies
	@if [ -d .venv ] && ! $(PYTHON) -c "import pip" >/dev/null 2>&1; then \
		echo "  Existing .venv is broken (shebangs point at a missing interpreter) — rebuilding"; \
		rm -rf .venv; \
	fi
	@test -d .venv || python3 -m venv .venv
	$(MAKE) deps PIP=.venv/bin/pip
	@echo "$(CURDIR)/services/debug" > $$(find .venv/lib -name site-packages -type d)/$(PROJECT).pth
	@echo "$(CURDIR)/services" >> $$(find .venv/lib -name site-packages -type d)/$(PROJECT).pth
	@echo "$(CURDIR)/services/relay_core" >> $$(find .venv/lib -name site-packages -type d)/$(PROJECT).pth
	@for f in env_examples/*; do \
		name=$$(basename "$$f"); \
		[ "$$name" = "env.test" ] && continue; \
		target="./.$${name}"; \
		if [ ! -f "$$target" ]; then \
			cp "$$f" "$$target"; \
			echo "  Created .$${name}"; \
		fi; \
	done
	@[ -f .env.test ] || echo "  NOTE: .env.test not auto-created — cp env_examples/env.test .env.test and set real paper-account values before running E2E tests."

deploy: ## Deploy infrastructure (Terraform + Docker) [SKIP_POST_CHECK=1]
	$(PYTHON) -m cli deploy $(if $(SKIP_POST_CHECK),--skip-post-check)

destroy: ## Permanently destroy all infrastructure
	$(PYTHON) -m cli destroy

pause: ## Snapshot droplet + delete (save costs)
	$(PYTHON) -m cli pause

resume: ## Restore droplet from snapshot
	$(PYTHON) -m cli resume

sanity-check-deployment: ## Run the claude sanity check against the droplet
	$(PYTHON) -m cli sanity-check-deployment

sync: ## Push .env + restart (S=service B=1 LOCAL_FILES=1 SKIP_E2E=1 SKIP_POST_CHECK=1 ENV=local)
	@$(_RESOLVE_ENV) \
	if [ "$$env" = "local" ]; then \
		$(PYTHON) -m cli check-local-env || exit 1; \
		$(auto_debug_replicas); \
		$(LOCAL_COMPOSE) up -d --force-recreate $(if $(B),--build); \
	else \
		$(PYTHON) -m cli sync $(S) $(if $(LOCAL_FILES),--local-files) $(if $(B),--build) $(if $(SKIP_E2E),--skip-e2e) $(if $(SKIP_POST_CHECK),--skip-post-check); \
	fi

poll: ## Trigger an immediate poll (RELAY=ibkr, IDX=1, V=1 verbose, REPLAY=N resend)
	@$(_RESOLVE_ENV) \
	relay="$(RELAY)"; \
	if [ "$$env" = "local" ]; then env_file=$(LOCAL_ENV); else env_file=.env; fi; \
	if [ -z "$$relay" ] && [ -f "$$env_file" ]; then relay=$$(. "./$$env_file" >/dev/null 2>&1; echo "$${RELAYS%%,*}"); fi; \
	relay=$${relay:-ibkr}; \
	CLI_ENV=$$env $(PYTHON) -m cli poll $$relay $(or $(IDX),1) $(if $(V),-v) $(if $(REPLAY),--replay $(REPLAY))

fake-fill: ## Send a made-up fill to a relay's notifiers, at their real destinations unless DEBUG_WEBHOOK_PATH is set; local stack unless ENV=prod, which needs that variable (RELAY=ibkr SIDE=buy SYMBOL= VOLUME= PRICE= EXEC_ID= ORDER_ID= COUNT= trades in one payload)
	@$(PYTHON) -m cli fake-fill $(if $(ENV),--env $(ENV)) $(if $(RELAY),--relay $(RELAY)) $(if $(SIDE),--side $(SIDE)) $(if $(SYMBOL),--symbol $(SYMBOL)) $(if $(VOLUME),--volume $(VOLUME)) $(if $(PRICE),--price $(PRICE)) $(if $(EXEC_ID),--exec-id $(EXEC_ID)) $(if $(ORDER_ID),--order-id $(ORDER_ID)) $(if $(COUNT),--count $(COUNT))

fake-failing-days: ## Have the failing notifiers of a relay look as if they had failed for DAYS more days, to see the warning and the pause; local stack only (DAYS=6 RELAY=ibkr)
	@$(PYTHON) -m cli fake-failing-days --days $(or $(DAYS),6) $(if $(ENV),--env $(ENV)) $(if $(RELAY),--relay $(RELAY))

encryption-key: ## Create the key that encrypts the secrets stored by the web console [CHANGE=1 | FINISH=1] [ENV=local]
	@$(_RESOLVE_ENV) \
	$(PYTHON) -m cli encryption-key --env $$env $(if $(CHANGE),--change) $(if $(FINISH),--finish)

$(LOCAL_KEY):
	@$(PYTHON) -m cli encryption-key --env local

$(E2E_KEY):
	@$(PYTHON) -m cli encryption-key --env e2e

reset-db: ## Drop dedup and meta tables (fresh state) [ENV=local, Y=1 to skip prompt]
	@$(_RESOLVE_ENV) \
	CLI_ENV=$$env $(PYTHON) -m cli reset-db $(if $(Y),--yes)

test-webhook: ## Send sample trades to webhook endpoint (make test-webhook [S=2] [ENV=local])
	@$(_RESOLVE_ENV) \
	CLI_ENV=$$env $(PYTHON) -m cli test-webhook $(S)

watermark-reset: ## Reset timestamp watermark to now [RELAY=ibkr or empty for all] [ENV=local]
	@$(_RESOLVE_ENV) \
	CLI_ENV=$$env $(PYTHON) -m cli watermark-reset $(if $(RELAY),--relay $(RELAY))

ibkr-flex-dump: ## Dump a live IBKR Flex XML response (make ibkr-flex-dump [F=/tmp/raw.xml] [S=_2] [LOOKBACK_DAYS=40])
	@test -f .env.relays || { echo "ERROR: .env.relays not found — create it from env_examples/env.relays"; exit 1; }; \
	set -a; . ./.env.relays; set +a; \
	suffix="$(S)"; \
	days="$(LOOKBACK_DAYS)"; days="$${days:-$$IBKR_FLEX_LOOKBACK_DAYS}"; \
	$(PYTHON) -m relays.ibkr.flex_dump \
		--token "$$(printenv "IBKR_FLEX_TOKEN$$suffix")" \
		--query-id "$$(printenv "IBKR_FLEX_QUERY_ID$$suffix")" \
		$${days:+--lookback-days $$days} \
		$(if $(F),--dump $(F))

ibkr-flex-refresh: ## Refresh IBKR Flex fixture (fetch + auto-detect AF/TC + sanitize) [S=_2] [LOOKBACK_DAYS=40]
	@raw=services/relays/ibkr/fixtures/raw.xml; \
	test -f .env.relays || { echo "ERROR: .env.relays not found — create it from env_examples/env.relays"; exit 1; }; \
	set -a; . ./.env.relays; set +a; \
	suffix="$(S)"; \
	days="$(LOOKBACK_DAYS)"; days="$${days:-$$IBKR_FLEX_LOOKBACK_DAYS}"; \
	$(PYTHON) -m relays.ibkr.flex_dump \
		--token "$$(printenv "IBKR_FLEX_TOKEN$$suffix")" \
		--query-id "$$(printenv "IBKR_FLEX_QUERY_ID$$suffix")" \
		$${days:+--lookback-days $$days} && \
	if grep -q '<TradeConfirm' $$raw; then \
		out=services/relays/ibkr/fixtures/trade_confirm_sample.xml; kind="Trade Confirmation"; \
	else \
		out=services/relays/ibkr/fixtures/activity_flex_sample.xml; kind="Activity Flex"; \
	fi; \
	$(PYTHON) services/relays/ibkr/fixtures/sanitize.py $$raw $$out && rm -f $$raw && \
	echo "Detected $$kind response -> $$out"

types: ## Regenerate TypeScript + Python types from Pydantic models
	PYTHONPATH=services $(PYTHON) schema_gen.py shared > types/typescript/shared/types.schema.json
	$(JSON2TS) types/typescript/shared/types.schema.json > types/typescript/shared/types.d.ts
	PYTHONPATH=services $(PYTHON) schema_gen.py relay_core.relay_models > types/typescript/relay_api/types.schema.json
	$(JSON2TS) types/typescript/relay_api/types.schema.json > types/typescript/relay_api/types.d.ts
	PYTHONPATH=services $(PYTHON) schema_gen.py market_data.models.dividends > types/typescript/market_data_api/types.schema.json
	$(JSON2TS) types/typescript/market_data_api/types.schema.json > types/typescript/market_data_api/types.d.ts
	@mkdir -p types/typescript/console_api
	PYTHONPATH=services $(PYTHON) schema_gen.py relay_core.console.models > types/typescript/console_api/types.schema.json
	$(JSON2TS) types/typescript/console_api/types.schema.json > types/typescript/console_api/types.d.ts
	@echo "Generated types/typescript/{shared,relay_api,market_data_api,console_api}/types.d.ts"
	$(PYTHON) gen_ts_barrels.py
	$(PYTHON) gen_python_types.py
	$(PYTHON) -m ruff check types/python/relayport_types/ --fix --quiet

test: console-test user-code-sandbox-test ## Run unit tests (Python + web console + user code sandbox)
	PYTHONPATH=.:services:services/relay_core:services/debug $(PYTHON) -m pytest -v

typecheck: console-typecheck user-code-sandbox-typecheck ## Run mypy strict type checking (+ tsc on the types package, the web console and the user code sandbox)
	MYPYPATH=services/relay_core:services $(PYTHON) -m mypy cli/
	MYPYPATH=services $(PYTHON) -m mypy services/shared/
	MYPYPATH=services $(PYTHON) -m mypy services/relay_core/
	MYPYPATH=services $(PYTHON) -m mypy services/relays/
	MYPYPATH=services $(PYTHON) -m mypy services/integrations/
	MYPYPATH=services/debug $(PYTHON) -m mypy services/debug/
	MYPYPATH=services $(PYTHON) -m mypy services/market_data/
	MYPYPATH=services $(PYTHON) -m mypy services/user_code_sandbox/tests/
	$(PYTHON) -m mypy scripts/
	$(PYTHON) -m mypy schema_gen.py
	$(PYTHON) -m mypy gen_python_types.py
	$(PYTHON) -m mypy gen_ts_barrels.py
	$(PYTHON) -m mypy types/python/relayport_types/
	$(TSC) --noEmit -p types/typescript/

lint: console-lint user-code-sandbox-lint markdown-format ## Run ruff linter (use FIX=1 to auto-fix) + format (Prettier) and lint (ESLint) the web console and the user code sandbox + format the Markdown files (Prettier)
	$(PYTHON) -m ruff check services/shared/ services/relay_core/ services/relays/ services/integrations/ services/debug/ services/market_data/ services/user_code_sandbox/tests/ cli/ scripts/ schema_gen.py gen_python_types.py gen_ts_barrels.py types/python/relayport_types/ $(if $(FIX),--fix)
	@if grep -rn '__all__' services/ types/ cli/ --include='*.py' --exclude-dir=node_modules; then echo "ERROR: __all__ is banned — use explicit re-exports"; exit 1; fi

$(CONSOLE_DEPS): $(CONSOLE_DIR)/package.json $(CONSOLE_DIR)/package-lock.json
	@command -v npm >/dev/null 2>&1 || { echo "ERROR: npm not found — the web console needs Node.js 20.19+ or 22.12+ (https://nodejs.org)"; exit 1; }
	cd $(CONSOLE_DIR) && npm ci
	@touch $@

console-deps: $(CONSOLE_DEPS) ## Install the web console's npm dependencies (only when the lockfile changed)

console-lint: $(CONSOLE_DEPS) ## Format (Prettier, rewrites files) then lint (ESLint) the web console
	cd $(CONSOLE_DIR) && npm run --silent lint

# Every Markdown file that git tracks or would track, except those of the two
# Node projects, which their own lint formats. With the web console's Prettier,
# so that the repo has one version of it (ibkr_bridge pins the same one: bump it
# in both repos together), and with the settings of .prettierrc, which an editor
# that formats on save applies too. git still lists a tracked file that was
# deleted or renamed without staging it: Prettier must skip it, not fail.
markdown-format: $(CONSOLE_DEPS) ## Format the Markdown files (Prettier, rewrites files)
	@git ls-files -z --cached --others --exclude-standard -- '*.md' ':!$(CONSOLE_DIR)' ':!$(USER_CODE_SANDBOX_DIR)' \
		| xargs -0 $(CONSOLE_DIR)/node_modules/.bin/prettier --write --log-level warn --no-error-on-unmatched-pattern

console-typecheck: $(CONSOLE_DEPS) ## Type-check the web console (tsc)
	cd $(CONSOLE_DIR) && npm run --silent typecheck

console-test: $(CONSOLE_DEPS) ## Run the web console's unit tests (Vitest)
	cd $(CONSOLE_DIR) && npm run --silent test

console-build: $(CONSOLE_DEPS) ## Build the web console bundle into services/console_ui/dist/
	cd $(CONSOLE_DIR) && npm run --silent build

console-dev: $(CONSOLE_DEPS) ## Run the web console dev server on :5173 (API=http://localhost:15011 to pick the backend)
	cd $(CONSOLE_DIR) && $(if $(API),CONSOLE_API_TARGET=$(API)) npm run dev

$(USER_CODE_SANDBOX_DEPS): $(USER_CODE_SANDBOX_DIR)/package.json $(USER_CODE_SANDBOX_DIR)/package-lock.json
	@command -v npm >/dev/null 2>&1 || { echo "ERROR: npm not found — the user code sandbox's checks need Node.js 24.12+ (https://nodejs.org)"; exit 1; }
	cd $(USER_CODE_SANDBOX_DIR) && npm ci
	@touch $@

user-code-sandbox-deps: $(USER_CODE_SANDBOX_DEPS) ## Install the user code sandbox's npm dependencies (only when the lockfile changed)

user-code-sandbox-lint: $(USER_CODE_SANDBOX_DEPS) ## Format (Prettier, rewrites files) then lint (ESLint) the user code sandbox
	cd $(USER_CODE_SANDBOX_DIR) && npm run --silent lint

user-code-sandbox-typecheck: $(USER_CODE_SANDBOX_DEPS) ## Type-check the user code sandbox (tsc)
	cd $(USER_CODE_SANDBOX_DIR) && npm run --silent typecheck

user-code-sandbox-test: $(USER_CODE_SANDBOX_DEPS) ## Run the user code sandbox's unit tests (node:test)
	cd $(USER_CODE_SANDBOX_DIR) && npm run --silent test

# Needs Docker, no relay and no secret: CI runs it. The container stays up.
user-code-sandbox-attack: ## Attack the real user code sandbox container (its E2E tests)
	@test -f $(E2E_ENV) || { echo "ERROR: $(E2E_ENV) not found — cp env_examples/env.test .env.test"; exit 1; }
	$(E2E_COMPOSE) build user_code_sandbox relays
	$(E2E_COMPOSE) up -d --force-recreate --no-deps user_code_sandbox
	PYTHONPATH=services $(PYTHON) -m pytest $(USER_CODE_SANDBOX_DIR)/tests/e2e/ -v

# Creates $(LOCAL_ENV) when it is missing. An existing one is never changed: the
# check names what it lacks.
check-local-env: $(LOCAL_ENV)
	@$(PYTHON) -m cli check-local-env

local-up: check-local-env ## Start full stack locally (no TLS, direct port access)
	@$(auto_debug_replicas); $(LOCAL_COMPOSE) up -d --build && { $(local_urls); echo ""; }

local-down: check-local-env ## Stop local stack
	$(LOCAL_COMPOSE) down

$(LOCAL_ENV):
	@cp env_examples/env.local $@
	@echo "  Created $@ from env_examples/env.local — console on, no relay connected, no notifier"

# One foreground session: the local stack, `docker compose watch` restarting a
# service when its source changes, and the console's Vite dev server. Ctrl-C
# ends all three; the stack is left running only if it was up before. The dev
# server runs in a subshell so the cleanup's compose calls run from the repo root.
dev: check-local-env $(LOCAL_KEY) $(CONSOLE_DEPS) ## Local dev: stack + backend restart on change + console UI with hot reload (Ctrl-C stops it)
	@$(auto_debug_replicas); \
	was_up=$$($(LOCAL_COMPOSE) ps -q relays 2>/dev/null); \
	$(LOCAL_COMPOSE) up -d --build || exit 1; \
	$(local_urls); \
	echo "  Console:     http://localhost:5173/console/  (user name: admin, password: CONSOLE_PASSWORD in $(LOCAL_ENV))"; \
	echo ""; \
	$(LOCAL_COMPOSE) watch --no-up & watch_pid=$$!; \
	cleanup() { \
		kill $$watch_pid 2>/dev/null; wait $$watch_pid 2>/dev/null; \
		if [ -n "$$was_up" ]; then \
			echo "  Local stack left running (it was up before make dev) — make local-down stops it"; \
		else \
			$(LOCAL_COMPOSE) down; \
		fi; \
	}; \
	trap cleanup EXIT; trap 'exit 0' INT TERM; \
	(cd $(CONSOLE_DIR) && npm run dev)

e2e-up: $(E2E_KEY) ## Start E2E test stack (relays + debug + user code sandbox)
	@test -f $(E2E_ENV) || { echo "ERROR: $(E2E_ENV) not found — cp env_examples/env.test .env.test and set real paper-account values"; exit 1; }
	@if curl -sf http://localhost:15011/health | grep -q '"status": "ok"'; then \
		echo "Stack already running and connected"; \
	else \
		$(E2E_COMPOSE) up -d --build; \
		echo "Waiting for relays..."; \
		relays_ready=false; \
		for i in $$(seq 1 10); do \
			if curl -sf http://localhost:15011/health | grep -q '"status": "ok"'; then \
				relays_ready=true; \
				echo "relays ready"; break; \
			fi; \
			sleep 3; \
		done; \
		if [ "$$relays_ready" != "true" ]; then \
			echo "ERROR: relays did not become healthy within 30s"; \
			exit 1; \
		fi; \
	fi

e2e-down: ## Stop and remove E2E test stack
	$(E2E_COMPOSE_DOWN) down

e2e-run: $(E2E_KEY) ## Run E2E tests (stack must be up; recreates containers to pick up .env.test changes)
	@$(E2E_COMPOSE) up -d --force-recreate --wait relays debug user_code_sandbox > /dev/null 2>&1
	$(PYTHON) -m pytest services/relay_core/tests/e2e/ $(USER_CODE_SANDBOX_DIR)/tests/e2e/ -v

e2e: ## Run E2E tests (starts/stops stack automatically)
	@test -f $(E2E_ENV) || { echo "ERROR: $(E2E_ENV) not found — cp env_examples/env.test .env.test and set real paper-account values"; exit 1; }
	@was_up=false; \
	if curl -sf http://localhost:15011/health | grep -q '"status": "ok"'; then \
		was_up=true; \
	fi; \
	$(MAKE) e2e-up && $(MAKE) e2e-run; ret=$$?; \
	if [ "$$was_up" = "false" ]; then $(MAKE) e2e-down; fi; \
	exit $$ret

logs: ## Stream logs (S=service ENV=local, default: poller on droplet)
	@$(_RESOLVE_ENV) \
	if [ "$$env" = "local" ]; then \
		$(PYTHON) -m cli check-local-env || exit 1; \
		$(LOCAL_COMPOSE) logs -f $(or $(S),relays); \
	else \
		. ./.env 2>/dev/null; . ./.env.droplet 2>/dev/null; \
		[ -n "$$DROPLET_IP" ] || { echo "Error: DROPLET_IP not set — run 'make deploy' first"; exit 1; }; \
		ssh -i $${SSH_KEY:-$$HOME/.ssh/$(PROJECT)} root@$$DROPLET_IP \
			'cd /opt/$(PROJECT) && docker compose -f docker-compose.yml logs -f $(or $(S),relays)'; \
	fi

stats: ## Show container resource usage
	@. ./.env 2>/dev/null; . ./.env.droplet 2>/dev/null; \
	[ -n "$$DROPLET_IP" ] || { echo "Error: DROPLET_IP not set — run 'make deploy' first"; exit 1; }; \
	ssh -i $${SSH_KEY:-$$HOME/.ssh/$(PROJECT)} root@$$DROPLET_IP \
		'docker stats --no-stream'

ssh: ## SSH into the droplet
	@. ./.env 2>/dev/null; . ./.env.droplet 2>/dev/null; \
	[ -n "$$DROPLET_IP" ] || { echo "Error: DROPLET_IP not set — run 'make deploy' first"; exit 1; }; \
	ssh -i $${SSH_KEY:-$$HOME/.ssh/$(PROJECT)} root@$$DROPLET_IP

