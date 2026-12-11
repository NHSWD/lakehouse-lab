# Agent protocol

## Handoff (Staff Engineer -> agent)
Give the agent: issue number and acceptance criteria, the research note path, the **worktree path**, the **branch**, owned paths, and
the definition of done. One task, one worktree, one branch.

## Result (agent -> Staff Engineer)
```
RESULT: DONE | BLOCKED
CHANGED: <files / PR url>
EVIDENCE: <commands run + output>
RISKS: <...>
QUESTION/OPTIONS/RECOMMENDATION: <only when BLOCKED: do not guess on cross-cutting matters>
```

## Worktrees and branches
`git worktree add -b <type>/<description> ../lakehouse-lab-wt/<name> <base>`. Branch names follow ADR-0001. Agents commit with
`Agent: <role>` trailers, push only their own branch, and never `main`. **Pushes are not auto-approved**: `.claude/settings.json`
has no `git push` allow rule (a wildcard cannot be made safe against refspecs like `x:main`), so every push prompts and the refspec
is reviewed; pushes to `main`, refspec/`+`/force/delete pushes are denied outright.

## QA verdict comment (machine-read by `make pr-ready`)
One comment per review. Lines must appear verbatim and alone on their line (`QA-Diff` is optional for the parser, required of QA unless the exception below applies):
```
QA-Verdict: APPROVED            # or CHANGES_REQUESTED
QA-Commit: <full 40-char head SHA reviewed>
QA-Diff: <64-hex fingerprint>   # see below; omitted when the head moved
```
followed by the human-readable review (what was run, per-criterion findings, issues). Add label `qa:approved` only on APPROVED. The
gate uses the **latest verdict comment written by an `OWNER`, `MEMBER` or `COLLABORATOR`** (`authorAssociation`, constant
`TRUSTED_ASSOCIATIONS` in `scripts/pr_ready.py`); the repo is public, so verdicts from anyone else are ignored; an authored push after approval changes the head SHA and invalidates it, so QA must re-review.

**QA-Diff and carry-over (ADR-0004).** QA gets the line by running `python3 scripts/qa_diff.py <n> <reviewed-head-sha>` (read-only). It
prints `QA-Diff: <fingerprint>`: the sha256 over `<status> <previous_filename or -> <filename> <blob sha>` lines of `pulls/{n}/files`, sorted
by path, computed by the same code (`scripts/prdiff.py`) the gate uses. **QA writes `QA-Diff` on every verdict except when the head moved**:
the helper reads `pulls/{n}` before and after paginating and exits non-zero without printing when the head changed in between or is not
the SHA QA reviewed (for example `update_pr.py` ran meanwhile). Then QA omits `QA-Diff` (or re-reviews at the new head); a verdict without
`QA-Diff` never carries over. Lists of 3000 files are refused. The gate accepts a verdict on an older `QA-Commit` only if the fingerprint
at the current head matches, every commit on the first-parent chain after `QA-Commit` (at most 250 steps) is a merge whose other parents are
already on the pinned base tip, CI is green on the head and the branch is up to date. **PRs that touch `scripts/update_pr.py`,
`scripts/prdiff.py`, `scripts/qa_diff.py` or `.claude/settings.json` get explicit QA scrutiny of what the scripts can call.**

## Keeping branches current and avoiding conflicts
Agents cannot rebase or force-push, and `git merge:*` stays denied; the only way an agent merges is the allow-listed wrapper
`scripts/merge_main.py` (see 'Resolving conflicts on your own branch'), which merges `origin/main` into its own feature branch. These rules
prevent most conflicts and say what happens when one still occurs. Team process; no permission change.
- **Hot files.** Files that many tasks touch (`Makefile`, `.github/workflows/*`, `tests/unit/test_makefile.py`,
  `.claude/settings.json`, `CLAUDE.md`, `docs/process/*`, `pyproject.toml`, `uv.lock`) are listed in each task issue under "Hot files".
  The Staff Engineer does **not** run two tasks in parallel that list the same hot file: they are serialized in the parallelism map, or
  split first (chore #62 will turn the Makefile, workflows and Makefile tests into per-area files).
- **Short-lived branches.** One task, one small PR. A task that cannot finish quickly is split.
- **Check before you open the PR.** Before the first push the agent runs `git fetch origin` and `git rev-list --count HEAD..refs/remotes/origin/main`.
  If the count is not 0 and the branch has no PR yet, it runs `python3 scripts/merge_main.py merge` before the first push and, on a conflict,
  resolves it as described in 'Resolving conflicts on your own branch'.
- **Push first, then update.** Once a PR exists, an agent that finds its branch behind (a) pushes its own commits, (b) runs
  `python3 scripts/update_pr.py <n>` (GitHub performs the merge asynchronously and answers 202), (c) waits until
  `gh pr view <n> --json headRefOid` shows a new head, (d) runs `git pull --ff-only`, and only then commits more work. It never
  updates while holding unpushed commits (local and remote would diverge and `--ff-only` would refuse). If GitHub reports a conflict,
  the agent stops and returns `RESULT: BLOCKED` with the conflicting files; it does not improvise.
- **Conflict scan after every merge.** After each merge to `main` the Staff Engineer lists the open PRs that now conflict
  (`scripts/pr_conflicts.py` once it exists, issue #61; until then `gh pr list --json number,headRefName,mergeable`, where
  `mergeable: CONFLICTING` marks a conflict; `mergeStateStatus` shows BLOCKED for every PR while review is required), updates the clean
  ones with `update_pr.py` as above, and starts the conflict handling below for the others immediately, while the resolution is small.
- **What QA's approval survives.** A clean `update_pr.py` merge keeps QA's approval only if the PR carries a `QA-Diff` line, none of the
  PR's own files also changed on `main` (otherwise the fingerprint changes: ADR-0004 s3 and s4), the chain is merge-only and CI is
  green. Hot files are the likeliest to change on both sides, so expect QA to review again when a PR touches one.
- **When a conflict happens.** The owning agent runs `python3 scripts/merge_main.py merge` on its own branch, resolves, commits and pushes
  normally (full flow, limits and the QA pre-step: 'Resolving conflicts on your own branch'). Because a resolution changes a PR file, QA does a
  **delta review** of the merge commit, but only after the pre-step there passes; otherwise QA reviews the whole PR. If the agent cannot
  resolve it, it runs `merge_main.py abort` and returns `RESULT: BLOCKED` with the conflicting files.

## Stack lock
Only one agent uses the running Docker stack/ports at a time: `make stack-lock` before, `make stack-unlock` after (always, even on failure).
The lock lives in the git common dir (`<repo>/.git/stack-lock`), so it is shared by every worktree.

## Bookkeeping lives in GitHub, not in files
Status, the merge queue and decisions are derived from GitHub, so they never need a PR of their own:
- **Status**: one pinned issue labelled `status`, edited in place by the Staff Engineer.
- **Merge queue**: `gh pr list --label ready-for-merge`; the management summary is a PR comment.
- **Decisions**: issues labelled `decision` (template `.github/ISSUE_TEMPLATE/decision.md`: context, options,
  recommendation). The executive's answer is a closing comment.
- **History**: `git log`, `gh pr list --state all`, closed `decision` issues.
- **No authored pushes after QA approval.** A new authored commit changes the head SHA and invalidates the verdict (a merge of the base made by
  `scripts/update_pr.py` can carry the verdict over, see the QA verdict section). Anything that must be kept
  in a file (an ADR, a research note, docs) is written **before** QA reviews, so QA reviews exactly what merges.

## Gate and merge
After **any merge to `main`** the Staff Engineer runs `python3 scripts/update_pr.py <n>` (or `make update-pr PR=<n>`, which prompts) for each open PR,
then the gate. The script's only write is `PUT /repos/{o}/{r}/pulls/{n}/update-branch` with `expected_head_sha`; it rejects every other method and endpoint.
Because update-branch merges the base INTO the head branch, `update_pr.py` also refuses (no PUT is sent) unless the PR is open, its head is in this
same repo (not a fork), and the head ref is neither the default branch nor `main` and passes the Conventional Branch check (ADR-0004 s2).
Filenames or base branch names with unusual characters (spaces, control characters) simply get no carry-over.
`make pr-ready PR=<n>` (or `python3 scripts/pr_ready.py <n>`) is read-only. When it passes, the Staff Engineer labels
`ready-for-merge` and posts the management summary as a PR comment. **Only the executive merges.**

## Make input and permissions
Validation: `make pr-ready PR=<n>` accepts digits only, `make conventions BASE=<ref>` safe ref characters only, `make doctor
DOCTOR_ARGS=...` only `[A-Za-z0-9 ._=-]`; values are exported and used quoted, so **shell-level** injection (`PR='1; cmd'`) is
prevented. **Make-level** expansion (`PR='$(shell cmd)1'`, any extra `X='$(shell ...)'`) happens before the recipe and cannot be
prevented by the Makefile. Therefore the allow list holds only exact `make <target>` strings without `*` (`make check`, `make
conventions`, ...); `make pr-ready` and `make doctor` are not allowed, so they prompt. Unprompted gate runs use `python3 scripts/pr_ready.py <n>`
(allowed as `python3 scripts/pr_ready.py *`, which validates its own argv). The same trust model covers `python3 scripts/conventions.py *`,
`python3 scripts/update_pr.py *` (digits-only argv; the only allowed write, see Gate and merge) and `python3 scripts/qa_diff.py *` (digits plus a 40-hex SHA, GET only);
`python3 scripts/merge_main.py *` (argv exactly `merge` or `abort`; see below); `make update-pr` is not allow-listed. Direct `gh api -X`/`--method` stays denied. `uv` is allowed only as `uv sync*`, `uv run ruff*`, `uv run pytest*`.
`git fetch` is allowed only as exact strings (`git fetch`, `git fetch origin`, `git fetch -q origin`, `git fetch --prune origin`, `git fetch origin main`), because git accepts abbreviated options (`--upl=<cmd>` runs a program) that substring denies cannot catch; the `git fetch*upload-pack*`, `*--exec*` and `*--u*` denies are best-effort defence in depth. `conventions.py commits` rejects a range starting with `-`. `make stack-unlock` has no owner check: anyone may release the lock.
In the gate, a required CI check must be `success` (skipped/neutral does not count), the latest run per check name wins, and a run
without `startedAt` counts as the newest.

## Resolving conflicts on your own branch (`scripts/merge_main.py`, decision #60)
`Bash(git merge:*)` stays denied (a deny outranks an allow), so agents merge only through the allow-listed wrapper
`python3 scripts/merge_main.py merge|abort`. It runs exactly `git fetch origin`, `git merge --no-edit refs/remotes/origin/main` (fully qualified, so a local branch or tag named `origin/main` is never picked up) and `git merge --abort`
(plus read-only `git symbolic-ref --short -q HEAD`, `git symbolic-ref --short -q refs/remotes/origin/HEAD`, `git status --porcelain`,
`git rev-parse -q --verify MERGE_HEAD`), via `subprocess` with `shell=False`, fixed argv, no `-c`, and every `GIT_*` variable removed from the
environment. It refuses unless the current branch passes the Conventional Branch check and is neither `main` nor the default branch; `merge` also
needs a clean worktree and no merge in progress. It never pushes. Trust model, as for the other allow-listed scripts: repo-local config and hooks
are trusted (a hostile `.git/config` or hook can run code on any git command). Only `GIT_*` is scrubbed: a global gitconfig in `HOME`/`XDG_CONFIG_HOME`
(`core.fsmonitor`), a fake `git` on `PATH`, `PYTHONPATH`/`sitecustomize`, `SSH_ASKPASS` and a `core.hooksPath` pointing into a tracked directory can all run
code too. `.gitattributes` alone runs nothing (a `merge=` driver executes only if config defines it). Guardrail, not boundary (see below).

Flow: `python3 scripts/merge_main.py merge`. Clean: run `make check`, push normally (prompts). Conflict: the script exits 1, lists the files and leaves the
merge in progress; resolve them, `git add`, `git commit` (no `--amend`, no rebase), `make check`, push normally. To give up: `merge_main.py abort`.
Before QA approval this is an ordinary push. After approval an authored push invalidates the verdict (see Bookkeeping). The gate does not care who
made a merge: a **clean** `merge_main.py merge` that changes none of the PR's files can carry over like an `update_pr.py` merge (ADR-0004), but a conflict
resolution that changes PR files does not, so QA re-reviews with a **delta review** (`.claude/agents/qa-reviewer.md`). Mandatory first step: after `git fetch origin`, QA may do a delta review only if ALL hold:
(a) `<merge>` is the current PR head (`gh pr view <n> --json headRefOid`); (b) it has exactly two parents (`git rev-list --parents -n1 <merge>`
prints `<merge>` followed by exactly two SHAs); (c) `<merge>^1` is the last reviewed SHA; (d) `git merge-base --is-ancestor <merge>^2
refs/remotes/origin/main` exits 0 (fully qualified: the short name can resolve to a local branch or tag). If any check fails, QA does a FULL review,
because `git show --cc` hides content taken unchanged from a parent. Only then review `git show --cc <merge>` and the resolved files.

## What the permission list is not
`.claude/settings.json` is a guardrail against accidents, **not a security boundary**: existing allows such as `git log:*` and
`git status:*` can be chained into command execution (`git log --output=`, `core.fsmonitor`), and `make test` runs agent-written code.
The real boundary is GitHub-side: branch protection on `main` (decision #13), the bot being a Write-only collaborator, and the executive's review.
