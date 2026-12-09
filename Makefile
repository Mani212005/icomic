.PHONY: all test lint build check check-ci check-compose lint-workflows bench guard-hermetic test-contracts test-migrations test-backend test-backend-realdb test-ai test-frontend test-e2e e2e-comic generate-contract-models check-contract-models install-contract-codegen fmt-backend lint-backend lint-ai lint-frontend build-backend build-frontend dev clean migrate-up migrate-down migrate-seed

OAPI_CODEGEN_VERSION := v2.6.0
DATAMODEL_CODEGEN_VERSION := 0.89.0
RUFF_VERSION := 0.17.3
PYRIGHT_VERSION := 1.1.407
OASDIFF_VERSION := v1.11.7
ACTIONLINT_VERSION := v1.7.10
PYRIGHT ?= npm exec --offline --yes --package=pyright@$(PYRIGHT_VERSION) -- pyright
BROWSER_SENTINEL := icomic-private-build-sentinel-71f18b
GO_BIN_DIR := $(shell go env GOBIN)
ifeq ($(GO_BIN_DIR),)
GO_BIN_DIR := $(shell go env GOPATH)/bin
endif
OAPI_CODEGEN := $(GO_BIN_DIR)/oapi-codegen
OASDIFF ?= $(GO_BIN_DIR)/oasdiff
ACTIONLINT ?= $(GO_BIN_DIR)/actionlint
OPENAPI_SPEC := contracts/openapi/ai-service.yaml
DATAMODEL_CODEGEN_ARGS := --input $(OPENAPI_SPEC) --input-file-type openapi --output-model-type pydantic_v2.BaseModel --target-python-version 3.10 --use-default --field-constraints --use-schema-description --strict-nullable --enum-field-as-literal all --disable-timestamp --formatters ruff-format ruff-check

all: check

guard-hermetic:
	python3 scripts/check_hermetic_test.py
	python3 scripts/check_readme_test.py
	python3 scripts/check_hermetic.py
	python3 scripts/check_generated_test.py
	python3 scripts/check_compose_test.py
	python3 scripts/ci_changes_test.py

.PHONY: install-oapi-codegen install-datamodel-codegen install-pyright check-adapter-types check-browser-bundle
install-pyright:
	npm exec --yes --package=pyright@$(PYRIGHT_VERSION) -- pyright --version

check-adapter-types:
	$(PYRIGHT) --project ai/pyrightconfig.json

check-browser-bundle:
	META_API_KEY=$(BROWSER_SENTINEL) DATABASE_URL=$(BROWSER_SENTINEL) REDIS_URL=$(BROWSER_SENTINEL) \
	  MEDIA_SIGNING_SECRET=$(BROWSER_SENTINEL) PROVIDER_SPEND_CAP_USD=$(BROWSER_SENTINEL) \
	  $(MAKE) build-frontend
	python3 scripts/check_hermetic.py --browser-bundle frontend/build --sentinel $(BROWSER_SENTINEL)

install-contract-codegen: install-oapi-codegen install-datamodel-codegen

install-oapi-codegen:
	go install github.com/oapi-codegen/oapi-codegen/v2/cmd/oapi-codegen@$(OAPI_CODEGEN_VERSION)

install-datamodel-codegen:
	uv tool install --with ruff==$(RUFF_VERSION) datamodel-code-generator==$(DATAMODEL_CODEGEN_VERSION)

generate-contract-models:
	$(OAPI_CODEGEN) -config backend/oapi-codegen.yaml -o backend/gen/types.go $(OPENAPI_SPEC)
	datamodel-codegen $(DATAMODEL_CODEGEN_ARGS) --type-overrides "$$(cat ai/datamodel-codegen-overrides.json)" --output ai/app/gen/models.py

check-contract-models:
	@tmp=$$(mktemp -d ai/.contract-codegen.XXXXXX); trap 'rm -rf "$$tmp"' EXIT; \
	  $(OAPI_CODEGEN) -config backend/oapi-codegen.yaml -o "$$tmp/types.go" $(OPENAPI_SPEC) && \
	  datamodel-codegen $(DATAMODEL_CODEGEN_ARGS) --type-overrides "$$(cat ai/datamodel-codegen-overrides.json)" --output "$$tmp/models.py" && \
	  python3 scripts/check_generated.py --generated-dir "$$tmp"

# Needs the docker compose plugin (no daemon). CI job: compose.
check-compose:
	python3 scripts/check_compose_test.py
	python3 scripts/check_compose.py

.PHONY: test-backup-restore
test-backup-restore:
	python3 scripts/backup_restore_smoke.py

# Needs PyYAML (contracts/requirements.txt). CI job: contracts.
.PHONY: install-actionlint
install-actionlint:
	go install github.com/rhysd/actionlint/cmd/actionlint@$(ACTIONLINT_VERSION)

lint-workflows:
	python3 scripts/check_workflows_test.py
	python3 scripts/check_workflows.py
	$(ACTIONLINT)

test-contracts:
	uv run --with-requirements contracts/requirements.txt python3 contracts/validate_test.py

.PHONY: install-oasdiff test-contract-compatibility
install-oasdiff:
	go install github.com/oasdiff/oasdiff@$(OASDIFF_VERSION)

test-contract-compatibility:
	UV_OFFLINE=1 uv run --with-requirements contracts/requirements.txt python3 contracts/validate_test.py --check-compatibility "$(OASDIFF)"

test-migrations:
	python3 deploy/validate_migrations_test.py

test-backend:
	( cd backend && go test -v -race ./... )

# Starts an isolated local PostgreSQL container unless CI supplies its service URL.
test-backend-realdb:
	@if [ -n "$${TEST_DATABASE_URL:-}" ]; then \
	  ( cd backend && go test -v -race -tags=realdb -count=1 ./internal/db ); \
	else \
	  docker compose -f deploy/docker-compose.realdb.yml up -d --wait || exit 1; \
	  trap 'docker compose -f deploy/docker-compose.realdb.yml down -v' EXIT; \
	  ( cd backend && TEST_DATABASE_URL='postgres://icomic@127.0.0.1:55432/icomic_test?sslmode=disable' go test -v -race -tags=realdb -count=1 ./internal/db ); \
	fi

test-ai:
	( cd ai && uv run --frozen pytest -v )

test-frontend:
	( cd frontend && npm test )

.PHONY: install-browser test-browser
install-browser:
	( cd frontend && npm exec -- playwright install chromium --only-shell )

test-browser:
	( cd frontend && npm run build:demo && node --test tests/browser/*.test.mjs )

# Single-process performance baselines for the image paths (not part of CI); BENCH_ARGS picks cases.
bench:
	( cd ai && uv run --frozen python tests/bench/bench.py --trace $(BENCH_ARGS) )

test-e2e:
	( cd ai && uv run --frozen pytest -v -c ../tests/e2e/pytest.ini ../tests/e2e )

e2e-comic:
	python3 scripts/e2e/comic_e2e.py $(E2E_ARGS)

test: guard-hermetic test-contracts test-migrations test-backend test-ai test-frontend

fmt-backend:
	( cd backend && test -z "$$(gofmt -l .)" )

lint-backend: fmt-backend
	( cd backend && go vet ./... )

lint-ai:
	( cd ai && uv run --frozen ruff check . && uv run --frozen ruff format --check . )

lint-frontend:
	( cd frontend && npm run check )

lint: lint-backend lint-ai lint-frontend test-contracts test-migrations

build-backend:
	( cd backend && go build -v ./... )

.PHONY: test-backend-entrypoint
test-backend-entrypoint:
	python3 scripts/check_backend_container.py --launch-only

build-frontend:
	( cd frontend && npm run build )

build: build-backend build-frontend

check: lint test build

# Everything CI runs, in one command: `check` plus the jobs it leaves out.
# Not covered locally: the service-images job (docker builds) and CI-only setup steps.
.NOTPARALLEL: check check-ci
check-ci: check check-contract-models test-contract-compatibility check-adapter-types check-compose test-backup-restore lint-workflows test-backend-realdb test-backend-entrypoint test-e2e check-browser-bundle test-browser

dev:
	docker compose -f deploy/docker-compose.yml up --build

migrate-up:
	docker compose -f deploy/docker-compose.yml exec -T postgres psql -U icomic -d icomic -f - < deploy/migrations/000001_initial_schema.up.sql

migrate-down:
	docker compose -f deploy/docker-compose.yml exec -T postgres psql -U icomic -d icomic -f - < deploy/migrations/000001_initial_schema.down.sql

migrate-seed:
	docker compose -f deploy/docker-compose.yml exec -T postgres psql -U icomic -d icomic -f - < deploy/seeds.sql

clean:
	rm -rf ai/.pytest_cache ai/.venv frontend/node_modules frontend/.svelte-kit frontend/build
