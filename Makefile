.DEFAULT_GOAL := help
.PHONY: help sync lint fmt test check conventions pr-ready doctor stack-lock stack-unlock

UV ?= uv
BASE ?= origin/main
# User-supplied values reach recipes only as quoted shell variables ("$$PR"), never by text expansion, and are
# validated with `case` first, so PR='1; cmd' or BASE='x; cmd' cannot inject commands.
export PR BASE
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

doctor: ## preflight: Docker, RAM, arch, ports (DOCTOR_ARGS="--strict --json --profile core")
	@python3 -I scripts/doctor.py $(DOCTOR_ARGS)

stack-lock: ## take the lock on the running Docker stack and ports (shared by all worktrees)
	@lock=$(STACK_LOCK); mkdir "$$lock" 2>/dev/null && echo "$$(git branch --show-current) $$(pwd) $$(date -u +%FT%TZ)" > "$$lock/owner" && echo "stack lock taken: $$lock" \
		|| { echo "stack lock held by: $$(cat "$$lock/owner" 2>/dev/null)"; exit 1; }

stack-unlock: ## release the stack lock
	@lock=$(STACK_LOCK); rm -f "$$lock/owner"; rmdir "$$lock" && echo "stack lock released"
