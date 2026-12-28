# mediaguru: common tasks. `make help` lists them. Requires uv (https://docs.astral.sh/uv/).
.DEFAULT_GOAL := help
UV ?= uv
RUN := $(UV) run

.PHONY: help sync fmt lint typecheck test check ci cov live live-x live-linkedin live-auth \
        api mcp auth-x auth-linkedin status graph graph-update build clean

help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

sync: ## Install dependencies (core + dev + api + mcp extras)
	$(UV) sync

# ---- quality gate (CI failure fix order: fmt -> lint -> typecheck -> test) ----
fmt: ## Format code
	$(RUN) ruff format .

lint: ## Lint and auto-fix
	$(RUN) ruff check . --fix

typecheck: ## Static type check (pyrefly)
	$(RUN) pyrefly check

test: ## Offline tests (stop on first failure, 90 % coverage gate)
	$(RUN) pytest -x

check ci: fmt lint typecheck test ## Full CI order

cov: ## Offline tests with an HTML coverage report
	$(RUN) pytest --cov-report=html

# ---- live tests: REAL accounts, public posts, X bills per post. Opt-in only. ----
live: ## Live tests for every platform that is ready (skips the rest)
	$(RUN) pytest -m live --no-cov -s tests/live

live-x: ## Live tests, X only
	$(RUN) pytest -m live --no-cov -s tests/live/test_live_x.py

live-linkedin: ## Live tests, LinkedIn only
	$(RUN) pytest -m live --no-cov -s tests/live/test_live_linkedin.py

live-auth: ## Interactive OAuth live test (opens the browser)
	MEDIAGURU_LIVE_AUTH=1 $(RUN) pytest -m live --no-cov -s tests/live/test_live_auth.py

# ---- run ----
api: ## REST API on http://127.0.0.1:8083
	$(RUN) mediaguru serve api

mcp: ## MCP server on http://127.0.0.1:8083/mcp
	$(RUN) mediaguru serve mcp

auth-x: ## Authorize the X account (browser)
	$(RUN) mediaguru auth x

auth-linkedin: ## Authorize the LinkedIn account (browser)
	$(RUN) mediaguru auth linkedin

status: ## Credentials / authorization / account per platform
	$(RUN) mediaguru status

scheduler: ## Schedule 7 days of posts
	$(RUN) mediaguru scheduler 7 --yes

run_scheduler: ## Publish the saved posts when their time comes
	$(RUN) mediaguru run_scheduler

scheduled_list: ## List the saved posts that are waiting, soonest first.
	$(RUN) mediaguru scheduled_list

history: ## Show recently published posts (newest first).
	$(RUN) mediaguru history

# ---- knowledge graph: always scope to src/ (never the repo root: notes/ is private) ----
graph: ## Build the graphify knowledge graph of src/ (use the /graphify src skill for the full flow)
	graphify update src

# ---- packaging ----
build: ## Build sdist and wheel
	$(UV) build

clean: ## Remove caches and build output
	rm -rf build dist .pytest_cache .ruff_cache htmlcov .coverage *.egg-info src/*.egg-info
	find . -name __pycache__ -type d -not -path "./.venv/*" -prune -exec rm -rf {} +

publish: build ## Publish to PyPI using the UV_PUBLISH_TOKEN environment variable
	uv publish