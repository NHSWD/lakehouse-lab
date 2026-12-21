# QA and gate
Read by `qa-reviewer` and the Staff Engineer. Behind or conflicting branches: `.claude/skills/branch-update/SKILL.md`. Handoff, result format and worktrees are in `agent-protocol.md`.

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

## Gate and merge
The `update-prs` workflow updates approved PR branches after a merge to `main` (ADR-0004 s5). `update_pr.py`'s only write is `PUT /repos/{o}/{r}/pulls/{n}/update-branch` with `expected_head_sha`; it rejects every other method and endpoint.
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
`python3 scripts/merge_main.py *` (argv exactly `merge` or `abort`; see below) and `python3 scripts/pr_conflicts.py *` (no arguments, GET only); `make update-pr` is not allow-listed. Direct `gh api -X`/`--method` stays denied. `uv` is allowed only as `uv sync*`, `uv run ruff*`, `uv run pytest*`.
`git fetch` is allowed only as exact strings (`git fetch`, `git fetch origin`, `git fetch -q origin`, `git fetch --prune origin`, `git fetch origin main`), because git accepts abbreviated options (`--upl=<cmd>` runs a program) that substring denies cannot catch; the `git fetch*upload-pack*`, `*--exec*` and `*--u*` denies are best-effort defence in depth. `conventions.py commits` rejects a range starting with `-`. `make stack-unlock` has no owner check: anyone may release the lock.
In the gate, a required CI check must be `success` (skipped/neutral does not count), the latest run per check name wins, and a run
without `startedAt` counts as the newest.

## Delta review of a `merge_main.py` merge
Mandatory first step: after `git fetch origin`, QA may do a delta review only if ALL hold:
(a) `<merge>` is the current PR head (`gh pr view <n> --json headRefOid`); (b) it has exactly two parents (`git rev-list --parents -n1 <merge>`
prints `<merge>` followed by exactly two SHAs); (c) `<merge>^1` is the last reviewed SHA; (d) `git merge-base --is-ancestor <merge>^2
refs/remotes/origin/main` exits 0 (fully qualified: the short name can resolve to a local branch or tag). If any check fails, QA does a FULL review,
because `git show --cc` hides content taken unchanged from a parent. Only then review `git show --cc <merge>` and the resolved files.
Then check every file the merge touched, look for conflict markers or unrelated changes, re-run `make check`, and review in full anything beyond conflict resolution.

## What the permission list is not
`.claude/settings.json` is a guardrail against accidents, **not a security boundary**: existing allows such as `git log:*` and
`git status:*` can be chained into command execution (`git log --output=`, `core.fsmonitor`), and `make test` runs agent-written code.
The real boundary is GitHub-side: branch protection on `main` (decision #13), the bot being a Write-only collaborator, and the executive's review.
