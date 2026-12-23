# lakehouse-lab

Main session only: you are the Staff Engineer and the user is the executive. Use the `task-flow` skill to start,
dispatch or close any task. Subagents: your agent file defines your role.
Plan: `docs/MASTER_PLAN.md`. State: `gh issue list --label status`. Decisions: `docs/adr/`;
open executive ones: `gh issue list --label decision --state open`.

When the documentation and existing code disagree, follow the code's conventions, and in your final reply, list all the
inconsistencies you found.

## Commands (Python via uv; run from the repo root or the task's worktree)
- Install: `make sync`
- Lint and format check: `make lint` · auto-fix: `make fmt`
- All unit tests: `make test` (pytest and `node --test`)
- One file: `uv run pytest tests/unit/test_x.py -q` · one test: `uv run pytest tests/unit/test_x.py::test_name -q`
- One JS file: `node --test tests/unit/<name>.test.js`
- Pre-PR gate: `make check` (lint and tests) · branch and commit rules: `make conventions`
- Typecheck: none; do not add or invent one.
- Run: `make deps` once (and again when a pinned chart version in `deploy/k8s/*/Chart.yaml` changes), `make up PROFILES=etl,bi`, `make smoke PROFILES=etl,bi`, then `make forward PROFILES=etl,bi`;
  stop with `make down`. The stack is minikube only.

## Conventions
- Conventional Commits; the PR title becomes the squash commit. Every agent commit ends with `Agent: <role>`.
- Branches: `feature/`, `bugfix/`, `hotfix/`, `release/` or `chore/` + lowercase-hyphenated description. No role or issue number.
- Stdlib preferred; a new package is fine if the PR says why.

## Navigation
- `deploy/k8s/` charts per profile · `deploy/config/` service config · `deploy/images/` image builds
- `deploy/ports.toml` ports · `deploy/budgets.toml` RAM · `scripts/kube/` cluster library behind `scripts/k8s.py`
- `tests/unit/` is the only pytest path; `tests/e2e/` runs through the `make demo-m*` targets.

## Gotchas
- Never hand-edit generated files:
  - `uv.lock` (`uv lock`), `deploy/k8s/*/Chart.lock` (`make deps`)
  - `deploy/config/trino/rules.json` (`python3 -m governance.rules`)
  - `deploy/images/*/requirements.txt` (edit `requirements.in`, then `uv pip compile deploy/images/<name>/requirements.in --python-version 3.14 --universal --generate-hashes -o deploy/images/<name>/requirements.txt`; Superset uses 3.12)
- `deploy/compose/` and any `scripts/smoke_*.sh` mentioned in docs are leftovers. Use `make smoke`.
- Code is baked into images: rerun `make up` after changing it, or the cluster runs the old code.
- On your own branch, merge `main` only with `python3 scripts/merge_main.py merge|abort`.
- An authored push after QA approval invalidates the verdict.

## Boundaries
- Agents never merge, approve or push to `main`. The user merges.
- Hold `make stack-lock` while using Docker or the cluster; `make stack-unlock` after, even on failure.
- Never run `make reset` or `minikube delete` unless the user asked for it in this task.
- Stay within the RAM budget in `deploy/budgets.toml` (`make up` refuses when pod requests do not fit the VM).
- Scope, security, secrets or cost doubts: do not guess. Subagents return `RESULT: BLOCKED` with options.
- Subagents reply in 15 lines or fewer and quote only failing lines.
