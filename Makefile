.DEFAULT_GOAL := help
VENV := .venv
PYTEST ?= $(VENV)/bin/pytest
PYTHON ?= $(VENV)/bin/python

# ── Bootstrap ────────────────────────────────────────────────────────────────

.PHONY: bootstrap
bootstrap: ## Create venv and install package with dev tools
	@./scripts/bootstrap.sh

# ── Quality ──────────────────────────────────────────────────────────────────

.PHONY: lint
lint: ## Run ruff linter and format check
	@test -d "$(VENV)" || { echo "No venv found. Run 'make bootstrap' first."; exit 1; }
	$(VENV)/bin/ruff check .
	$(VENV)/bin/ruff format --check .

.PHONY: format
format: ## Auto-fix lint issues and reformat code
	@test -d "$(VENV)" || { echo "No venv found. Run 'make bootstrap' first."; exit 1; }
	$(VENV)/bin/ruff check --fix .
	$(VENV)/bin/ruff format .

.PHONY: test
test: ## Run the test suite
	@test -d "$(VENV)" || { echo "No venv found. Run 'make bootstrap' first."; exit 1; }
	$(VENV)/bin/pytest -q

.PHONY: test-install
test-install: ## Run install.sh in clean containers (needs Docker and network)
	tests/install/run.sh

.PHONY: e2e
e2e: ## Run the live e2e tier (needs HYDRADB_E2E_BASE_URL and HYDRADB_E2E_API_KEY)
	HYDRADB_E2E=1 $(PYTEST) -m live tests/e2e/live -v -rxXs -p no:cacheprovider

.PHONY: e2e-record
e2e-record: ## Re-record the simulator fixtures from a real API (same variables as e2e)
	$(PYTHON) -m tests.e2e.sim.record

.PHONY: coverage
coverage: ## Run tests with coverage report
	@test -d "$(VENV)" || { echo "No venv found. Run 'make bootstrap' first."; exit 1; }
	$(VENV)/bin/pytest --cov=hydradb_cli --cov-report=term-missing -q

# ── Utilities ────────────────────────────────────────────────────────────────

.PHONY: clean
clean: ## Remove build artifacts and caches
	rm -rf build/ dist/ *.egg-info src/*.egg-info
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name '*.pyc' -delete 2>/dev/null || true

.PHONY: help
help: ## Show this help message
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'
