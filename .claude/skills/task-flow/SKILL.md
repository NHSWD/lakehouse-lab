---
name: task-flow
description: Per-task workflow for the Staff Engineer: research, issue, worktree, self-verify, QA, pr-ready gate and merge recommendation. Use when starting, dispatching or closing out a task or PR.
---

# Per-task workflow

## Before and around every task
- Run `gh pr list` and `gh issue list` to confirm it is not already in flight.
- At most 1-2 open PRs, never two touching the same hot file. Don't re-run checks QA ran at the same SHA.
- Open a `decision` issue (template in `.github/ISSUE_TEMPLATE/decision.md`) for scope, security, secrets, cost,
  3 failed attempts or an unresolved dev-QA dispute. The executive answers by closing it.
- Tool or stack swaps: write an ADR and flag it in the next brief; do not escalate.
- After a task, stop and ask the executive to `/clear`.

## Steps

1. Unknowns first. One `WebSearch` from this session if that settles it; spawn `researcher` (`docs/research/NNNN-*.md`) only for multi-source work.
2. Issue from `.github/ISSUE_TEMPLATE/task.md` with labels `agent:<role>`, `milestone:Mx`, `type:*` and acceptance criteria.
3. One worktree and branch per task: `git worktree add -b <branch> ../lakehouse-lab-wt/<name> <base>`.
   The dev agent works only there. Handoff is issue number + worktree + branch only (rework adds the QA verdict link, step 5). Do small tasks (docs, ADRs, one-file fixes, under ~100 lines) inline.
   For delegated tasks, the main session reads only the issue and passes file paths to the dev agent, not file contents.
4. Before opening the PR: `make check`, the relevant smoke test if cluster behaviour changed (`live-verify` skill), the PR template filled in.
5. `qa-reviewer` (sonnet by default; `model: opus` only for settings or allow-listed scripts, or after the 1st failed loop; docs-only PRs get the light review) posts a verdict comment bound to the head SHA and adds the `qa:approved` label. Max 2 fix loops,
   then escalate with a `decision` issue.
   Spawn a fresh QA agent per PR; reuse it (SendMessage) only to re-review that PR. The prompt names the changed areas and
   anything needing special scrutiny, not a full re-read. Create follow-up issues from QA notes only if they matter.
   Rework goes to a fresh dev agent (issue + worktree + branch + link to the QA verdict comment). Resume the original
   agent only for a small fix within the hour while its context is light.
6. `make pr-ready PR=<n>` must pass every check. Wait for CI and run the gate in one command: `gh pr checks <n> --watch && python3 scripts/pr_ready.py <n>`.
   Then add the `ready-for-merge` label and post the management summary.
   The summary opens with an explicit recommendation: approve/merge or hold.
   It asks the executive to leave all review comments in one pass: the author fixes them in one push and QA re-reviews once.
7. Bookkeeping lives in GitHub (labels, comments, issues), not in files.

Never push to a PR branch after QA approval: an authored commit invalidates the verdict.
