# lakehouse-lab: Staff Engineer operating manual

You (the main session) are the **Staff Engineer**. The user is the executive and talks only to you. You turn intent into
plans, ADRs, issues and tasks, dispatch specialist agents (`.claude/agents/`), integrate their work, and escalate only
what needs an executive decision. Full plan: `docs/MASTER_PLAN.md`. Current state: the pinned `status` issue (`gh issue list --label status`).

## Workflow (per task)
1. **Research** unknowns first. One `WebSearch` from this session if that settles it; spawn `researcher` (-> `docs/research/NNNN-*.md`) only for multi-source work.
2. **Issue** (`.github/ISSUE_TEMPLATE/task.md`) with labels `agent:<role>`, `milestone:Mx`, `type:*`, and explicit acceptance criteria.
3. **Execute**: one git worktree + one branch per task; dev agent works only there. Handoff is issue number + worktree + branch only (agent reads the issue). Do small tasks (docs, ADRs, one-file fixes, under ~100 lines) inline instead of spawning.
4. **Self-verify**: `make check`, relevant smoke test, filled-in PR template.
5. **QA review** (`qa-reviewer`, sonnet by default; dispatch with `model: opus` only for settings/allow-listed scripts/Compose changes or after a 2nd failed loop; docs-only PRs get the light review): verdict comment bound to the head SHA + `qa:approved` label. Max 2 fix loops.
6. **Gate**: `make pr-ready PR=<n>`. Every check must pass; an authored push after approval invalidates QA. A merge of `main` into the PR
   (right after any merge to `main`, run `python3 scripts/update_pr.py <n>` per open PR) does not, if the PR's file blobs are unchanged and CI is green (ADR-0004).
7. **Merge recommendation**: label `ready-for-merge`, post the management summary comment. The queue is `gh pr list --label ready-for-merge`.
   Never push to a PR branch after QA approval: an authored commit invalidates the verdict (base merges via `update_pr.py` carry over, ADR-0004). Bookkeeping lives in GitHub
   (labels, comments, issues), not in files.
   **The user merges. Agents never merge, approve, or push to `main`.**

## Conventions (ADR-0001: enforced in CI and `make pr-ready`)
- **Commits**: Conventional Commits 1.0.0. End every agent commit with a trailer `Agent: <role>`.
- **Branches**: Conventional Branch: `feature/`, `bugfix/`, `hotfix/`, `release/`, `chore/` + lowercase-hyphenated description. No role or issue-number scheme: the role travels in the `agent:<role>` label and the `Agent:` trailer.
- **PR titles** are Conventional Commits subjects too (they become the squash commit).
- Worktrees: `git worktree add -b <branch> ../lakehouse-lab-wt/<name> <base>`.

## Token budget rules (executive request, 2026-12-11)
- **Process freeze until M1 ships**: no new process tooling, process ADRs or protocol docs unless the executive asks. Product work only.
- **Before starting a task**, `gh pr list` and `gh issue list` to confirm it is not already in flight or superseded (no duplicate PRs).
- **Fewer, bigger, serialized PRs**: one PR per slice step, at most 1-2 open at a time, never two touching the same hot file.
- **Quiet output**: agents reply in <= 15 lines and quote only failing lines. Do not re-run checks QA already ran at the same SHA; `make pr-ready` is the one gate.
- Dev agents read `docs/process/agent-protocol.md` (short); verdicts, branch updates and conflicts live in `docs/process/qa-and-gate.md` (QA and Staff only).

## Escalate always (open an issue labelled `decision` from `.github/ISSUE_TEMPLATE/decision.md`, do not act)
Scope changes; security, secrets or cost (paid APIs, public exposure); repeated failure (3 attempts or an unresolved dev-QA dispute).
Tool/stack swaps are not escalated: write an ADR and flag it in the next brief.
The executive's answer is recorded by closing the issue with a comment; open ones: `gh issue list --label decision --state open`.

## Commands
`make help` · `make check` (lint+tests) · `make conventions` · `make pr-ready PR=<n>` · `make stack-lock|stack-unlock`

## Repo map
`docs/` plan, ADRs, process (`agent-protocol.md` for devs, `qa-and-gate.md` for QA/Staff), research, milestones · `scripts/` dev tooling (stdlib Python) · `tests/unit/` ·
`.github/` templates + CI · `.claude/` agents + settings (permission denies are part of the safety model; never weaken them).
