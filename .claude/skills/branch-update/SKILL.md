---
name: branch-update
description: Bring a feature branch up to date with main or resolve its conflicts. Use when a branch or PR is behind or conflicting, and after each merge to main.
---

## Keeping branches current and avoiding conflicts
Agents cannot rebase or force-push, and `git merge:*` stays denied; the only way an agent merges is the allow-listed wrapper
`scripts/merge_main.py` (see 'Resolving conflicts on your own branch'), which merges `origin/main` into its own feature branch. These rules
prevent most conflicts and say what happens when one still occurs. Team process; no permission change.
- **Hot files.** Files that many tasks touch (`Makefile`, `.github/workflows/*`, `tests/unit/test_makefile.py`,
  `.claude/settings.json`, `CLAUDE.md`, `docs/process/*`, `pyproject.toml`, `uv.lock`) are listed in each task issue under "Hot files".
  The Staff Engineer does **not** run two tasks in parallel that list the same hot file: they are serialized in the parallelism map, or
  split first.
- **Fewer, bigger PRs.** One task, one PR; related small changes go into one task. PRs are serialized: at most 1-2 open at a time.
- **Check before you open the PR.** Before the first push the agent runs `git fetch origin` and `git log --oneline HEAD..refs/remotes/origin/main`.
  If that lists any commit and the branch has no PR yet, it runs `python3 scripts/merge_main.py merge` before the first push and, on a conflict,
  resolves it as described in 'Resolving conflicts on your own branch'. A moved `main` is never a reason to start a fresh branch.
- **Push first, then update.** Once a PR exists, an agent that finds its branch behind (a) pushes its own commits with `git push`
  (prompts), (b) runs `python3 scripts/update_pr.py <n>` (GitHub performs the merge asynchronously and answers 202), (c) polls
  `gh pr view <n> --json headRefOid` for up to about 2 minutes until it shows a new head, (d) runs
  `git pull --ff-only origin <branch>` (prompts), and only then commits more work. It never updates while holding unpushed commits
  (local and remote would diverge and `--ff-only` would refuse). If GitHub reports a conflict, or the head has not changed after
  2 minutes, the agent stops and returns `RESULT: BLOCKED` with the conflicting files or the unchanged head SHA; it does not
  improvise. For a conflict, the Staff Engineer re-dispatches an agent to do the conflict step ('When a conflict happens').
- **Conflict scan after every merge.** After each merge to `main` the Staff Engineer lists the open PRs that now conflict
  (`python3 scripts/pr_conflicts.py`; `mergeStateStatus` shows BLOCKED for every PR while review is required) and starts the
  conflict handling below for them immediately, while the resolution is small. The Staff Engineer also closes any PR that the merge
  superseded.
- **What QA's approval survives.** A clean `update_pr.py` merge keeps QA's approval only if the PR carries a `QA-Diff` line, none of the
  PR's own files also changed on `main` (otherwise the fingerprint changes: ADR-0004 s3 and s4), the chain is merge-only and CI is
  green. Hot files are the likeliest to change on both sides, so expect QA to review again when a PR touches one.
- **When a conflict happens.** The Staff Engineer dispatches an agent to the PR's worktree and branch. If `update_pr.py` has merged into the
  branch since the last pull, the agent first runs `git pull --ff-only origin <branch>` (prompts; otherwise its later push is not a
  fast-forward). It then runs `python3 scripts/merge_main.py merge`, resolves, commits and pushes
  normally (full flow, limits and the QA pre-step: 'Resolving conflicts on your own branch'). Because a resolution changes a PR file, QA does a
  **delta review** of the merge commit, but only after the pre-step there passes; otherwise QA reviews the whole PR. If the agent cannot
  resolve it, it runs `merge_main.py abort` and returns `RESULT: BLOCKED` with the conflicting files.

## Resolving conflicts on your own branch (`scripts/merge_main.py`, decision #60)
`Bash(git merge:*)` stays denied (a deny outranks an allow), so agents merge only through the allow-listed wrapper
`python3 scripts/merge_main.py merge|abort`. It runs exactly `git fetch origin`, `git merge --no-edit refs/remotes/origin/main` (fully qualified, so a local branch or tag named `origin/main` is never picked up) and `git merge --abort`
(plus read-only `git symbolic-ref --short -q HEAD`, `git symbolic-ref --short -q refs/remotes/origin/HEAD`, `git status --porcelain`,
`git rev-parse -q --verify MERGE_HEAD`), via `subprocess` with `shell=False`, fixed argv, no `-c`, and every `GIT_*` variable removed from the
environment. It refuses unless the current branch passes the Conventional Branch check and is neither `main` nor the default branch; `merge` also
needs a clean worktree and no merge in progress. It never pushes. Trust model, as for the other allow-listed scripts: repo-local config and hooks
are trusted (a hostile `.git/config` or hook can run code on any git command). Only `GIT_*` is scrubbed: a global gitconfig in `HOME`/`XDG_CONFIG_HOME`
(`core.fsmonitor`), a fake `git` on `PATH`, `PYTHONPATH`/`sitecustomize`, `SSH_ASKPASS` and a `core.hooksPath` pointing into a tracked directory can all run
code too. `.gitattributes` alone runs nothing (a `merge=` driver executes only if config defines it). Guardrail, not boundary (see "What the permission list is not" in `docs/process/qa-and-gate.md`).

Flow: after an `update_pr.py` merge, `git pull --ff-only origin <branch>` first (prompts); then `python3 scripts/merge_main.py merge`. Clean: run `make check`, push normally (prompts). Conflict: the script exits 1, lists the files and leaves the
merge in progress; resolve them, `git add`, `git commit` (no `--amend`, no rebase), `make check`, push normally. To give up: `merge_main.py abort`.
Before QA approval this is an ordinary push. After approval an authored push invalidates the verdict (see `docs/process/agent-protocol.md`). The gate does not care who
made a merge: a **clean** `merge_main.py merge` that changes none of the PR's files can carry over like an `update_pr.py` merge (ADR-0004), but a conflict
resolution that changes PR files does not, so QA re-reviews with a **delta review** ("Delta review" in `docs/process/qa-and-gate.md`). Before the delta review, QA checks the preconditions in `docs/process/qa-and-gate.md`.
