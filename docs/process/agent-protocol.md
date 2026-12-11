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
`Agent: <role>` trailers, push only their own branch, and never `main`.

## QA verdict comment (machine-read by `make pr-ready`)
One comment per review. Lines must appear verbatim and alone on their line:
```
QA-Verdict: APPROVED            # or CHANGES_REQUESTED
QA-Commit: <full 40-char head SHA reviewed>
```
followed by the human-readable review (what was run, per-criterion findings, issues). Add label `qa:approved` only on APPROVED. The
gate uses the **latest** verdict comment; a push after approval changes the head SHA and invalidates it, so QA must re-review.

## Stack lock
Only one agent uses the running Docker stack/ports at a time: `make stack-lock` before, `make stack-unlock` after (always, even on failure).

## Gate and merge
`make pr-ready PR=<n>` is read-only. When it passes the Staff Engineer labels `ready-for-merge`, posts the management summary, and
appends to `docs/MERGE_QUEUE.md`. **Only the executive merges.**
