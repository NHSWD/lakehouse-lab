# lakehouse-lab

The main session is the Staff Engineer; the user is the executive and talks only to it. It plans, writes ADRs and issues,
dispatches the agents in `.claude/agents/`, integrates their work and escalates executive decisions.
Plan: `docs/MASTER_PLAN.md`. Current state: `gh issue list --label status`. Decisions: `docs/adr/`.

When the documentation and existing code disagree, follow the code's conventions, and in your final reply, list all the
inconsistencies you found.

## Commands (Python via uv; run from the repo root or the task's worktree)
- Install: `make sync`
- Lint + format check: `make lint` · auto-fix: `make fmt`
- All tests: `make test` · one file: `uv run pytest tests/unit/test_x.py -q` · one test: `uv run pytest tests/unit/test_x.py::test_name -q`
- Pre-PR gate (lint + tests): `make check`. There is no typecheck target.
- Convention check on this branch: `make conventions`
- Merge gate: `make pr-ready PR=<n>`
- Stack: `make doctor`, `make env`, `make up PROFILES=etl,bi`, `make smoke-core`, `make down`; hold `make stack-lock` while using Docker, `make stack-unlock` after.
- `make reset CONFIRM=yes` deletes all stack volumes and `.env`. Run it only when the user asks.
- `make k8s-reset CONFIRM=yes` destroys the minikube cluster and its data. Run it only when the user asks.

## Navigation
- Open the file you need from this map before searching. Scope Grep with `path`/`glob` to one directory; never search
  `.venv/`, `build/`, `transform/target/`, `transform/logs/` or `uv.lock`.
- `deploy/compose/` services and profiles · `deploy/ports.toml` host and container (`CPORT_*`) ports · `deploy/budgets.toml` RAM
- `transform/models/` dbt bronze/silver/gold · `ingestion/` · `orchestration/` Dagster · `governance/` · `spark/`
- `scripts/` tooling behind the Makefile · `tests/unit/` (the only pytest testpath) · `tests/e2e/`
- Hub files most changes touch: `Makefile`, `deploy/compose/docker-compose.yml`, `deploy/ports.toml`, `scripts/gen_env.py`.

## Per-task workflow
Use the `task-flow` skill (`.claude/skills/task-flow/SKILL.md`). Path-specific rules are in `.claude/rules/`.

## Conventions (ADR-0001, enforced by CI and `make pr-ready`)
- Commits and PR titles are Conventional Commits 1.0.0 (the PR title becomes the squash commit).
- Every agent commit ends with the trailer `Agent: <role>`.
- Branches: `feature/`, `bugfix/`, `hotfix/`, `release/` or `chore/` + lowercase-hyphenated description. No role or issue number in the name.

## Gotchas
- A push by an author after QA approval invalidates the verdict.
- Merging `main` into a PR branch does not invalidate it if the PR's file blobs are unchanged and CI is green (ADR-0004).
- On your own branch, merge `main` with `python3 scripts/merge_main.py merge|abort`. Raw `git merge` is denied.
- Never weaken the permission denies in `.claude/settings.json`; they are part of the safety model.

## Token budget (executive request, 2026-12-11)
- Before starting a task, run `gh pr list` and `gh issue list` to confirm it is not already in flight or superseded.
- Fewer, bigger, serialized PRs: at most 1-2 open at a time, never two touching the same hot file.
- Agents reply in <= 15 lines and quote only failing lines. Do not re-run checks QA already ran at the same SHA.
- Dev agents read `docs/process/agent-protocol.md`; verdicts, branch updates and conflicts are in `docs/process/qa-and-gate.md` (QA and Staff; dev agents only its branch-update and conflict sections, when needed).

## Boundaries
- Agents never merge, approve or push to `main`. The user merges (queue: `gh pr list --label ready-for-merge`).
- Escalate, don't act: open an issue from `.github/ISSUE_TEMPLATE/decision.md` labelled `decision` for scope changes,
  anything touching security, secrets or cost (paid APIs, public exposure), and repeated failure (3 attempts, or an unresolved dev-QA dispute).
  The executive answers by closing the issue with a comment. Open ones: `gh issue list --label decision --state open`.
- Tool or stack swaps are not escalated: write an ADR and flag it in the next brief.
- Stay within the RAM budget in ADR-0002 (`make up` refuses above 24 GiB).
