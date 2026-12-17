# NetStudio developer commands.
# `.env` is loaded here; the ports and the compose project are derived from DEV_SLOT (one slot
# per clone, so that several clones run side by side on one machine) unless .env sets them.

-include .env

DEV_SLOT ?= 0
DB_PORT ?= 5432$(DEV_SLOT)
REDIS_PORT ?= 6379$(DEV_SLOT)
WEB_PORT ?= 800$(DEV_SLOT)
COMPOSE_PROJECT_NAME ?= netstudio-s$(DEV_SLOT)
CELERY_BROKER_URL ?= redis://127.0.0.1:$(REDIS_PORT)/0
# Dev-only Fernet key (same as .env.example), for clones whose .env does not set it. Only with
# DEBUG on: outside DEBUG a missing key must stop the start (config/settings.py refuses this one).
ifneq ($(filter 1 true yes on True TRUE Yes On,$(DEBUG)),)
FIELD_ENCRYPTION_KEY ?= AiCkSu5PseZeo9mE48FxItSjwXRDPPs9OvF8tQSIKLk=
endif

export

# The daemon go.mod asks for Go 1.26: an older local go fetches that toolchain.
GO := GOTOOLCHAIN=auto go

COMPOSE := docker compose -f docker-compose.dev.yml -p $(COMPOSE_PROJECT_NAME)
MANAGE := uv run python manage.py

.DEFAULT_GOAL := help
.PHONY: help env up down reset-db migrate run worker worker-up worker-restart worker-logs manage test lint fmt migrations-check \
	contract daemon-test licenses daemon-dist agent-test agent-dist shellcheck e2e-fake e2e-host js-test ui-check image prod-smoke check

help: ## List the targets
	@grep -hE '^[a-z0-9-]+:.*## ' $(filter-out .env,$(MAKEFILE_LIST)) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'
	@echo "  slot $(DEV_SLOT): project $(COMPOSE_PROJECT_NAME), postgres $(DB_PORT), redis $(REDIS_PORT), web $(WEB_PORT)"

env:
	@test -f .env || { echo "Missing .env: cp .env.example .env, then set DEV_SLOT" >&2; exit 1; }

up: env ## Start PostgreSQL and Redis of this slot and wait until they are healthy
	$(COMPOSE) up -d --wait

down: ## Stop the services of this slot, worker included (data kept)
	$(COMPOSE) --profile worker down

reset-db: ## Stop the services of this slot and delete their volumes
	$(COMPOSE) --profile worker down -v

migrate: up ## Apply the migrations
	$(MANAGE) migrate --noinput

run: migrate ## Run the dev server on 0.0.0.0:800<slot>
	$(MANAGE) runserver 0.0.0.0:$(WEB_PORT)

worker: up ## Run the Celery worker with beat (solo pool, which macOS needs)
	uv run celery -A config worker --pool=solo -B --loglevel=info

worker-up: migrate ## Run the Celery worker with beat in Docker (instead of make worker)
	$(COMPOSE) --profile worker up -d --build --wait celery

worker-restart: env ## Restart the Docker worker, to load a code change
	$(COMPOSE) --profile worker restart celery

worker-logs: env ## Follow the logs of the Docker worker
	$(COMPOSE) --profile worker logs -f celery

manage: env ## Run a management command: make manage cmd="shell"
	$(MANAGE) $(cmd)

# Tests in parallel, one process (and test database) per core by default; TEST_PARALLEL=1 runs
# them in one process (to debug one test).
TEST_PARALLEL ?= auto
test: up ## Run the Django tests, without the e2e ones (app=apps.core to narrow), in parallel
	$(MANAGE) test --noinput --parallel $(TEST_PARALLEL) --exclude-tag e2e $(app)

lint: ## ruff check, ruff format --check, and no NetMap internals in static/js
	uv run ruff check .
	uv run ruff format --check .
	@if grep -Rn "view\.\(zoomPan\|deviceRenderer\|linkRenderer\)" static/js; then \
		echo "static/js reaches NetMap internals: use the public NetMap API" >&2; exit 1; fi

fmt: ## Fix lint issues and format the code
	uv run ruff check --fix .
	uv run ruff format .

migrations-check: env ## Fail if a model change has no migration
	$(MANAGE) makemigrations --check --dry-run

contract: up ## Daemon API contract: replay tests/contract/ against Django and the Go client
	$(MANAGE) test --noinput apps.daemonapi.tests.test_contract
	cd daemon && $(GO) test -count=1 -run '^TestContract$$' -v ./internal/api

e2e-fake: up ## Fake host: live server + fakedaemon scenarios of tests/fakedaemon/
	$(MANAGE) test --noinput --tag e2e $(app)

e2e-host: up ## Full scenario on the dev lab host, under its lock
	tests/e2e/full.sh

js-test: ## Unit tests of the studio and map JavaScript (node --test, tests/js/)
	node --test tests/js/*.test.mjs

ui-check: up ## Browser scenarios of tests/ui/ with agent-browser, against runserver
	tests/ui/run.sh $(scenario)

daemon-test: ## Go daemon: gofmt, go vet (macOS and Linux) and go test -race
	@cd daemon && unformatted="$$("$$($(GO) env GOROOT)/bin/gofmt" -l .)" && \
		{ test -z "$$unformatted" || { echo "gofmt needed: $$unformatted" >&2; exit 1; }; }
	cd daemon && $(GO) vet ./... && GOOS=linux $(GO) vet ./...
	cd daemon && $(GO) test -race -count=1 ./...

# The daemon version is the NetStudio version, from pyproject.toml, plus the build: the
# git short sha of the clone (`0.1.0+3f2a9c1`, `+dev` outside Git). version.txt next to the
# binaries tells the server which build it serves (host page "Update available").
DAEMON_VERSION = $(shell sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -1)
DAEMON_BUILD = $(or $(shell git rev-parse --short HEAD 2>/dev/null),dev)
DAEMON_FULL_VERSION = $(DAEMON_VERSION)+$(DAEMON_BUILD)
DAEMON_LDFLAGS = -s -w -X netstudio/daemon/internal/version.Daemon=$(DAEMON_FULL_VERSION)
# DAEMON_DIST_DIR, else the old AGENT_DIST_DIR (read during the transition), else var/daemon-dist.
DAEMON_DIST := $(or $(DAEMON_DIST_DIR),$(AGENT_DIST_DIR),var/daemon-dist)

licenses: ## Write the licenses of the Go modules linked into the daemon (after a dependency change)
	@mkdir -p var
	cd daemon && $(GO) run ./tools/licenses > "$(CURDIR)/var/licenses.tmp" && \
		mv "$(CURDIR)/var/licenses.tmp" internal/licenses/THIRD_PARTY_LICENSES.txt

daemon-dist: ## Build the daemon for linux/amd64 and linux/arm64 into var/daemon-dist (served by /install/)
	mkdir -p $(DAEMON_DIST)
	for arch in amd64 arm64; do \
		(cd daemon && GOOS=linux GOARCH=$$arch CGO_ENABLED=0 $(GO) build -trimpath \
			-ldflags "$(DAEMON_LDFLAGS)" -o "$(abspath $(DAEMON_DIST))/netstudio-daemon-linux-$$arch" \
			./cmd/netstudio-daemon) || exit 1; \
	done
	echo "$(DAEMON_FULL_VERSION)" > "$(DAEMON_DIST)/version.txt"
	@ls -l $(DAEMON_DIST)

# Old names of daemon-test and daemon-dist, kept as aliases (renamed 2026-11-03).
agent-test: daemon-test
agent-dist: daemon-dist

shellcheck: ## shellcheck the daemon install script and the dev lab host scripts
	shellcheck daemon/install/daemon.sh
	# dev/labhost/ and tests/e2e/ (the dev lab host) are not in the public repository.
	shellcheck -x -S warning $(wildcard dev/labhost/*.sh tests/e2e/*.sh) tests/ui/*.sh tests/deploy/*.sh deploy/entrypoint.sh

image: ## Build the production image (Dockerfile) as netstudio:<version>
	docker build --build-arg DAEMON_BUILD=$(DAEMON_BUILD) -t netstudio:$(DAEMON_VERSION) .

prod-smoke: ## Production stack from the image (docker-compose.yml) checked through Caddy, then removed
	tests/deploy/smoke.sh

check: lint shellcheck migrations-check test contract js-test daemon-test ## The gate before every push
	@echo "make check: OK"

# Targets of the add-on package, when its folder is there.
-include enterprise/enterprise.mk
