.DEFAULT_GOAL := help
.PHONY: help sync lint fmt test check conventions pr-ready update-pr doctor up stack-lock stack-unlock

UV ?= uv
BASE ?= origin/main
# Shell level: PR, BASE, DOCTOR_ARGS and PROFILES reach recipes only as exported variables used quoted ("$$PR") and are
# validated with `case` first, so PR='1; cmd' cannot inject shell commands.
# Make level: GNU Make expands $(shell ...) inside ANY command-line variable before the recipe runs, and no Makefile
# can prevent that. Hence the permission allow list contains only exact `make <target>` strings (no `*`); anything
# with arguments prompts. Use `python3 scripts/pr_ready.py <n>` for an unprompted gate run.
export PR BASE DOCTOR_ARGS PROFILES
# Absolute paths from the Makefile's own directory, so `make -f /path/Makefile up` works from any cwd and the guard
# and `up` use the same compose file.
MAKEFILE_DIR := $(dir $(abspath $(firstword $(MAKEFILE_LIST))))
COMPOSE_FILE_ABS := $(MAKEFILE_DIR)deploy/compose/docker-compose.yml
BUDGET_PY := $(MAKEFILE_DIR)scripts/budget.py
# One lock for every worktree: the git common dir is shared (a plain relative path would be per-worktree).
STACK_LOCK = "$$(git rev-parse --path-format=absolute --git-common-dir)/stack-lock"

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
	@case "$$BASE" in ""|-*|*[!A-Za-z0-9._/-]*) echo "invalid BASE (allowed: A-Za-z0-9._/-, no leading dash)"; exit 2;; esac
	python3 scripts/conventions.py branch "$$(git branch --show-current)"
	python3 scripts/conventions.py commits "$$BASE"..HEAD --require-agent

pr-ready: ## ready-for-merge gate: make pr-ready PR=<n>
	@case "$$PR" in ""|*[!0-9]*) echo "usage: make pr-ready PR=<n> (digits only)"; exit 2;; esac
	@python3 scripts/pr_ready.py "$$PR"

update-pr: ## update a PR branch with its base via GitHub (ADR-0004): make update-pr PR=<n>
	@case "$$PR" in ""|*[!0-9]*) echo "usage: make update-pr PR=<n> (digits only)"; exit 2;; esac
	@python3 scripts/update_pr.py "$$PR"

doctor: ## preflight: Docker, RAM, arch, ports (DOCTOR_ARGS="--strict --json --profile core")
	@case "$$DOCTOR_ARGS" in *[!A-Za-z0-9\ ._=-]*) echo "invalid DOCTOR_ARGS (allowed: A-Za-z0-9 space . _ = -)"; exit 2;; esac; \
		python3 -I scripts/doctor.py $$DOCTOR_ARGS

up: ## budget-guarded start: make up PROFILES=etl,bi (core always included; refuses above 20 GiB, ADR-0002)
	@case "$$PROFILES" in *[!a-z0-9,\ -]*) echo "invalid PROFILES (allowed: a-z 0-9 comma space dash)"; exit 2;; esac; \
		f="$(COMPOSE_FILE_ABS)"; \
		python3 -I "$(BUDGET_PY)" --compose-file "$$f" check --profiles "$$PROFILES" || exit $$?; \
		norm="$$(python3 -I "$(BUDGET_PY)" normalize --profiles "$$PROFILES")" || exit $$?; \
		COMPOSE_PROFILES="$$norm" docker compose -f "$$f" up -d

stack-lock: ## take the lock on the running Docker stack and ports (shared by all worktrees)
	@lock=$(STACK_LOCK); mkdir "$$lock" 2>/dev/null && echo "$$(git branch --show-current) $$(pwd) $$(date -u +%FT%TZ)" > "$$lock/owner" && echo "stack lock taken: $$lock" \
		|| { echo "stack lock held by: $$(cat "$$lock/owner" 2>/dev/null)"; exit 1; }

stack-unlock: ## release the stack lock (no owner check: anyone may release it)
	@lock=$(STACK_LOCK); rm -f "$$lock/owner"; rmdir "$$lock" && echo "stack lock released"
