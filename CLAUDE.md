# lakehouse-lab

The main session is the Staff Engineer; the user is the executive and talks only to it. It plans, writes ADRs and issues,
dispatches the agents in `.claude/agents/`, integrates their work and escalates executive decisions.
Workflow: `task-flow` skill (`.claude/skills/task-flow/SKILL.md`). Path rules: `.claude/rules/`.
Plan: `docs/MASTER_PLAN.md`. State: `gh issue list --label status`. Decisions: `docs/adr/`.

When the documentation and existing code disagree, follow the code's conventions, and in your final reply, list all the
inconsistencies you found.

## Commands (Python via uv; run from the repo root or the task's worktree)
- Install: `make sync` · Lint + format check: `make lint` · auto-fix: `make fmt`
- All tests: `make test` (pytest, then `node --test tests/unit/*.test.js`)
- One file: `uv run pytest tests/unit/test_x.py -q` · one test: `uv run pytest tests/unit/test_x.py::test_name -q`
- Pre-PR gate: `make check` (lint + tests). There is no typecheck target.
- Branch conventions: `make conventions` · Merge gate: `make pr-ready PR=<n>`
- Stack: `make doctor`, `make env`, `make deps`, `make up PROFILES=etl,bi`, `make smoke PROFILES=etl,bi`, `make forward`, `make down`.
  Hold `make stack-lock` while using Docker, `make stack-unlock` after.
- `make reset CONFIRM=yes` destroys the minikube cluster, all data volumes and `.env`. Run it only when the user asks.

## Navigation / code intelligence
- Order: open the file from the map below → Grep scoped with `path`/`glob` to one directory → broad search only as a last resort.
  No symbol/graph tool is installed; if `.mcp.json` ever adds one (Serena, CodeGraph), use it before Grep for definitions and references.
- Never search `.venv/`, `build/`, `transform/target/`, `transform/logs/`, `.git/`, `.ruff_cache/`, `.pytest_cache/` or `uv.lock`.
- `deploy/k8s/` Helm charts per profile · `deploy/config/` service config · `deploy/images/` image builds · `deploy/ports.toml` host and container (`CPORT_*`) ports · `deploy/budgets.toml` RAM
- `transform/models/` dbt bronze/silver/gold · `ingestion/` · `orchestration/` Dagster · `governance/` · `spark/` · `semantic/` · `ai/` · `apps/`
- `scripts/` tooling behind the Makefile; `scripts/kube/` is the cluster library · `tests/unit/` (the only pytest testpath) · `tests/e2e/`
- Hub files most changes touch: `Makefile`, `scripts/k8s.py` (and `scripts/kube/`), `deploy/ports.toml`, `scripts/gen_env.py`.

## Conventions (ADR-0001; CI and `make pr-ready` enforce them)
- Conventional Commits 1.0.0; the PR title becomes the squash commit.
- Every agent commit ends with the trailer `Agent: <role>`.
- Branches: `feature/`, `bugfix/`, `hotfix/`, `release/` or `chore/` + lowercase-hyphenated description. No role or issue number.

## Gotchas
- A push by an author after QA approval invalidates the verdict. Merging `main` into a PR branch does not, if the PR's file blobs are unchanged and CI is green (ADR-0004).
- On your own branch, merge `main` with `python3 scripts/merge_main.py merge|abort`. Raw `git merge` is denied.
- Never weaken the permission denies in `.claude/settings.json`; they are part of the safety model.
- Never hand-edit generated files: `uv.lock` (`uv lock`), `deploy/k8s/*/Chart.lock` (`make deps`), `deploy/images/*/requirements.txt`
  (edit `requirements.in`, then `uv pip compile deploy/images/<name>/requirements.in --python-version 3.12 --universal --generate-hashes -o deploy/images/<name>/requirements.txt`).
- `deploy/compose/` is an untracked leftover (Compose was removed in #293); ignore it.

## Boundaries
- Agents never merge, approve or push to `main`. The user merges (queue: `gh pr list --label ready-for-merge`).
- Escalate, don't act: open an issue from `.github/ISSUE_TEMPLATE/decision.md` labelled `decision` for scope changes,
  anything touching security, secrets or cost, and repeated failure (3 attempts, or an unresolved dev-QA dispute).
  The executive answers by closing the issue. Open ones: `gh issue list --label decision --state open`.
- Tool or stack swaps are not escalated: write an ADR and flag it in the next brief.
- Stay within the RAM budget in ADR-0002 (`make up` refuses above 24 GiB).

## Token budget (executive request, 2026-12-11)
- Before a task, run `gh pr list` and `gh issue list` to confirm it is not already in flight.
- At most 1-2 open PRs, never two touching the same hot file. Agents reply in <= 15 lines and quote only failing lines.
- Don't re-run checks QA already ran at the same SHA. Dev agents read `docs/process/agent-protocol.md`;
  verdicts, branch updates and conflicts are in `docs/process/qa-and-gate.md`.
