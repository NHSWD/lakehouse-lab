# ADR-0004: Branch updates and QA verdict carry-over

- Status: accepted
- Tag: **team**, flagged as a **gate-semantics change** (executive chose option (b) in decision #43)
- Date: 2026-12-11
- Deciders: executive (decision #43), Staff Engineer
- Inputs: `scripts/pr_ready.py`, `docs/process/agent-protocol.md`, `.claude/settings.json`

## Context
When a PR merges, every other open PR falls behind `main`, and `make pr-ready` fails ("branch up to date with base"). Agents cannot
fix that themselves (`git merge`, force pushes and rebase-then-push are denied), so the executive had to click "Update branch". The
update also changes the head SHA, so the QA verdict (bound to the SHA) goes stale although the PR's own change is identical.

## Decision

### 1. Updating a branch
`scripts/update_pr.py <n>` (digits-only argv, wrapper `make update-pr PR=<n>`) calls GitHub's server-side update-branch endpoint
(`PUT /repos/{owner}/{repo}/pulls/{n}/update-branch`, expected head = current head). GitHub creates the merge commit. No local merge,
no force, no rebase. The Staff Engineer runs it for every open PR **right after any merge to `main`**, and before the gate.
`gh api*merge*` and `gh pr merge` stay denied; the endpoint name contains no `merge`.

### 2. Verdict carry-over
The QA verdict gains a third machine-read line, written by the reviewer:
```
QA-Diff: <fingerprint>
```
**Fingerprint** = sha256 over the lines `<status> <path> <blob-sha>` for every file in the PR's changed-file list
(GitHub compare `base...head`, `files[].status`, `files[].filename`, `files[].sha`), sorted by path. It is based on the **blob SHAs
of the PR's files at the head**, not on patch text, so line-number shifts caused by unrelated changes on `main` do not alter it, while
any change to a file the PR touches does.

The gate accepts a verdict whose `QA-Commit` is **not** the current head only if all of these hold:
1. the verdict has a `QA-Diff` line and the recomputed fingerprint at the current head equals it;
2. every commit between `QA-Commit` and the head is a merge commit (`parents > 1`) and `QA-Commit` is an ancestor of the head;
3. CI is green on the current head (existing check; this is what covers semantic interaction with the new `main`);
4. the usual checks still hold (branch up to date, no unresolved threads, PR template complete).

Otherwise behaviour is unchanged: the verdict is stale and QA re-reviews. A verdict without a `QA-Diff` line never carries over.

### 3. Why this keeps the rule
"No push after approval" exists so QA reviews exactly what merges. Under 2, the PR's own contribution (the content of every file it
changes) is byte-identical to what QA reviewed, no authored commit was added (merges only), and CI re-ran on the combined result.
Anything else, including a commit from the author, a changed file, or a file that `main` also modified, invalidates QA as before.
If `main` modified a file the PR touches, the fingerprint changes and QA re-reviews: conservative on purpose.

### 4. Not decided here
An Action that updates branches automatically on every push to `main`. Commits made with `GITHUB_TOKEN` do not trigger workflows, so
the required checks would never run on the new head; a PAT would be needed, which is a secrets matter and goes to the executive as
its own decision if wanted. Until then the Staff Engineer runs the script in-session.

## Alternatives considered
- **Tooling only**: no gate change, but a QA run per open PR per merge.
- **GitHub merge queue**: auto-update and CI on the merged result, but it does not solve verdict binding and changes how the executive merges.
- **Patch-text fingerprint** (`gh pr diff`): simpler, but unrelated changes to `main` shift hunk headers and cause false invalidations.
- **Do nothing**: the executive keeps updating branches by hand.

## Consequences
- `pr_ready.py`, the verdict format, `docs/process/agent-protocol.md` and the qa-reviewer definition change (task P0, issue #46).
  Until P0 merges, branch updates still need the executive and QA re-reviews every new SHA.
- QA must write `QA-Diff` on every verdict. The fingerprint is computed by the same script the gate uses, so reviewer and gate agree.
- An attacker-controlled merge commit could only carry over if every changed file's blob is identical, which makes the carried
  content identical by construction; the residual risk is a merge that changes files **outside** the PR's list, which CI must catch.

## Review
Revisit after the first five carry-overs or the first incident where a carried-over PR broke `main`.
