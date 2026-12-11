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
One comment per review. Lines must appear verbatim and alone on their line:
```
QA-Verdict: APPROVED            # or CHANGES_REQUESTED
QA-Commit: <full 40-char head SHA reviewed>
```
followed by the human-readable review (what was run, per-criterion findings, issues). Add label `qa:approved` only on APPROVED. The
gate uses the **latest verdict comment written by an `OWNER`, `MEMBER` or `COLLABORATOR`** (`authorAssociation`, constant
`TRUSTED_ASSOCIATIONS` in `scripts/pr_ready.py`); the repo is public, so verdicts from anyone else are ignored; a push after approval changes the head SHA and invalidates it, so QA must re-review.

## Stack lock
Only one agent uses the running Docker stack/ports at a time: `make stack-lock` before, `make stack-unlock` after (always, even on failure).
The lock lives in the git common dir (`<repo>/.git/stack-lock`), so it is shared by every worktree.

## Make input and permissions
`make pr-ready PR=<n>` accepts digits only and `make conventions BASE=<ref>` safe ref characters only; values reach the shell as
quoted variables. Allow rules are explicit targets (`make check`, `make pr-ready PR=*`, `uv run ruff*`, ...), never `make:*`/`uv:*`.
In the gate, a required CI check must be `success` (skipped/neutral does not count) and the latest run per check name wins.

## Gate and merge
`make pr-ready PR=<n>` is read-only. When it passes the Staff Engineer labels `ready-for-merge`, posts the management summary, and
appends to `docs/MERGE_QUEUE.md`. **Only the executive merges.**
