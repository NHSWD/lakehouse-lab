.DEFAULT_GOAL := help
.PHONY: help sync lint fmt test check conventions pr-ready doctor stack-lock stack-unlock

UV ?= uv
BASE ?= origin/main

help: ## list targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*?## ' '{printf "  %-14s %s\n", $$1, $$2}'

sync: ## install the dev environment
	$(UV) sync --frozen

lint: ## ruff lint + format check
	$(UV) run ruff check .
	$(UV) run ruff format --check .

fmt: ## auto-format
	$(UV) run ruff check --fix .
	$(UV) run ruff format .

test: ## unit tests
	$(UV) run pytest -q

check: lint test ## everything a dev agent runs before opening a PR

conventions: ## Conventional Commits/Branch + Agent trailer on this branch (BASE=origin/main)
	python3 scripts/conventions.py branch "$$(git branch --show-current)"
	python3 scripts/conventions.py commits $(BASE)..HEAD --require-agent

pr-ready: ## ready-for-merge gate: make pr-ready PR=<n>
	@test -n "$(PR)" || { echo "usage: make pr-ready PR=<n>"; exit 2; }
	@python3 scripts/pr_ready.py $(PR)

doctor: ## preflight: Docker, RAM, arch, ports (DOCTOR_ARGS="--strict --json --profile core")
	@python3 -I scripts/doctor.py $(DOCTOR_ARGS)

stack-lock: ## take the lock on the running Docker stack and ports
	@mkdir .stack-lock 2>/dev/null && echo "$$(git branch --show-current) $$(date -u +%FT%TZ)" > .stack-lock/owner && echo "stack lock taken" \
		|| { echo "stack lock held by: $$(cat .stack-lock/owner 2>/dev/null)"; exit 1; }

stack-unlock: ## release the stack lock
	@rm -rf .stack-lock && echo "stack lock released"
