---
name: task-flow
description: Per-task workflow for the Staff Engineer: research, issue, worktree, self-verify, QA, pr-ready gate and merge recommendation. Use when starting, dispatching or closing out a task or PR.
---

# Per-task workflow

1. Unknowns first. One `WebSearch` from this session if that settles it; spawn `researcher` (`docs/research/NNNN-*.md`) only for multi-source work.
2. Issue from `.github/ISSUE_TEMPLATE/task.md` with labels `agent:<role>`, `milestone:Mx`, `type:*` and acceptance criteria.
3. One worktree and branch per task: `git worktree add -b <branch> ../lakehouse-lab-wt/<name> <base>`.
   The dev agent works only there. Handoff is issue number + worktree + branch only. Do small tasks (docs, ADRs, one-file fixes, under ~100 lines) inline.
4. Before opening the PR: `make check`, the relevant smoke test, the PR template filled in.
5. `qa-reviewer` (sonnet by default; `model: opus` only for settings, allow-listed scripts or Compose changes, or after a 2nd failed loop; docs-only PRs get the light review) posts a verdict comment bound to the head SHA and adds the `qa:approved` label. Max 2 fix loops,
   then escalate with a `decision` issue.
6. `make pr-ready PR=<n>` must pass every check. Then add the `ready-for-merge` label and post the management summary.
   The summary opens with an explicit recommendation: approve/merge or hold.
7. Bookkeeping lives in GitHub (labels, comments, issues), not in files.

After any merge to `main`, open PRs need updating (ADR-0004). The `update-prs` workflow does this for PRs labelled `qa:approved` or `ready-for-merge` once its App is configured;
run `python3 scripts/update_pr.py <n>` for any other open PR, or for all of them until then.
Never push to a PR branch after QA approval: an authored commit invalidates the verdict.
