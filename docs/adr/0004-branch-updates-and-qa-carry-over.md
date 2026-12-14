# ADR-0004: Branch updates and QA verdict carry-over

- Status: accepted
- Tag: **team**, flagged as a **gate-semantics and permissions change** (executive decisions #43 and #48)
- Date: 2026-12-11
- Deciders: executive (#43 option b, #48 option b), Staff Engineer
- Inputs: `scripts/pr_ready.py`, `docs/process/agent-protocol.md`, `.claude/settings.json`, QA review of the first draft (PR #47)
- Amends: ADR-0001 "Merge safety model" (QA binding, and its sentence that write-method `gh api` calls are denied) and the "any push invalidates QA" rule in `CLAUDE.md`,
  `docs/process/definition-of-done.md` and `docs/MASTER_PLAN.md` (see Consequences)

## Context
When a PR merges, every other open PR falls behind `main`, and `make pr-ready` fails ("branch up to date with base"). Agents cannot
fix that themselves (`git merge`, force pushes and rebase-then-push are denied), so the executive had to click "Update branch". The
update also changes the head SHA, so the QA verdict (bound to the SHA) goes stale although the PR's own change is identical.

## Decision

### 1. Updating a branch
`scripts/update_pr.py <n>` (digits-only argv, wrapper `make update-pr PR=<n>`) calls GitHub's server-side update-branch endpoint
(`PUT /repos/{owner}/{repo}/pulls/{n}/update-branch`, with `expected_head_sha` set to the head it read). GitHub creates the merge
commit. No local merge, no force, no rebase. The Staff Engineer runs it for every open PR **right after any merge to `main`**,
before the gate.

### 2. Permissions (executive decision #48, option b)
Today `.claude/settings.json` denies `gh api*-X*`, `gh api*--method*` and `gh api*merge*`, so a direct `gh api -X PUT
.../update-branch` is blocked, and that stays. The script can make the call because permission rules match the outer command. The
change is **one allow rule for exactly `python3 scripts/update_pr.py *`**, the same trust model as `pr_ready.py` and
`conventions.py`. `make update-pr` is a convenience for humans and is not allow-listed (Make-level expansion, see
`docs/process/agent-protocol.md`). No deny is removed or narrowed.
Limits of that trust: the allow rule trusts the script file, which agents can edit. Backstops: branch protection on `main` (checks
plus the executive's review), the existing denies on merge, refs and pushes to `main`, and a QA rule: **any PR that touches
`scripts/update_pr.py` or `.claude/settings.json` gets explicit QA scrutiny of what the script can call**. `update_pr.py` (not `pr_ready.py`) may only call the update-branch endpoint and read PR,
commit and compare data, and must reject any other endpoint or method.

### 3. Verdict carry-over
The QA verdict gains a third machine-read line, written by the reviewer:
```
QA-Diff: <fingerprint>
```
**Fingerprint** = sha256 over one line per changed file, sorted by path: `<status> <previous_filename or -> <filename> <sha>`.
The list comes from `GET /repos/{o}/{r}/pulls/{n}/files` (paginated; GitHub caps it at 3000 files). If the list has 3000 entries
the PR is treated as truncated and **no carry-over is allowed**. (The compare API is not used: it caps the file list at 300 and does
not paginate.) `sha` is the blob SHA of the file at the head; for a removed file GitHub reports the blob before deletion, which is
stable and harmless for this purpose. Hashing blob SHAs, not patch text, means line shifts caused by unrelated `main` changes do not
alter the fingerprint, while any change to a file the PR touches does.

The gate accepts a verdict whose `QA-Commit` is **not** the current head only if all of these hold:
1. the verdict has a `QA-Diff` line and the fingerprint recomputed at the current head equals it;
2. **the PR side is merge-only**: walking the **first-parent chain** from the head back to `QA-Commit` (at most 250 steps, otherwise
   refuse), `QA-Commit` is found on that chain, **every commit on the chain after `QA-Commit`** (not `QA-Commit` itself, which
   normally has one parent) has at least 2 parents, and each of their parents other than the first is an ancestor of (or equal to)
   the pinned base SHA. (Commits that a merge brings in from `main` are single-parent squash commits, so
   "every commit since QA-Commit is a merge" would never hold; the chain rule looks only at the PR side.);
3. CI is green on the current head (existing check; this is what covers semantic interaction with the new `main`);
4. the usual checks still hold (branch up to date, no unresolved threads, PR template complete).

**Binding to one head and one base.** `pulls/{n}/files` takes no SHA, so the procedure pins it from both sides, for the gate and
identically for QA when it computes `QA-Diff`: (1) read `pulls/{n}` once: head SHA `H` and the base branch tip `B`; (2) paginate
`pulls/{n}/files`; (3) read `pulls/{n}` again: `head.sha` must still equal `H`, otherwise refuse (the next run retries); (4) run the
chain walk from `H`, and use `B` for the ancestor checks and for `behind_by`, so `main` moving between API calls cannot cause a
mismatch. The fingerprint, the chain and CI are therefore all evaluated for the same `H`. **For QA, `H` must equal the SHA it
reviewed and writes as `QA-Commit`**: if `pulls/{n}` reports a different head when QA computes `QA-Diff` (for example because
`update_pr.py` moved the PR meanwhile), QA omits `QA-Diff` or re-reviews at the new head. Otherwise a fingerprint of merged content
QA never saw could be attached to a verdict on the older commit. (Alternative left to P0 if it proves
simpler: fingerprint the git trees of the merge base and `H`, which is SHA-bound, includes file modes and has no file cap.)
Otherwise behaviour is unchanged: the verdict is stale and QA re-reviews. A verdict
without a `QA-Diff` line never carries over.

### 4. Why this keeps the rule
"No push after approval" exists so QA reviews exactly what merges. Under section 3 the content of every file the PR changes is
byte-identical (by blob) to what QA reviewed, no authored commit was added on the PR side (merges of the base only), and CI re-ran on
the combined result. Anything else, including an authored commit, a changed file, or a file that `main` also modified, changes the
fingerprint or breaks the chain rule and invalidates QA as before. A merge that alters a file in the PR's list changes that file's
blob and is caught.
**Residual risks, accepted:** a mode-only change (executable bit) to a file already in the PR's list does not change a blob SHA
(a mode-only change to any other file shows up as a new `changed` entry and is caught); the list-truncation case is refused
rather than hashed partially; interaction between the PR and new `main` content is covered only by CI.

### 5. Updating from CI (decided 2026-12-14 by the executive, issue #77; replaces "not decided here")
`.github/workflows/update-prs.yml` runs `update_pr.py` on every push to `main`, for open PRs labelled `qa:approved` or
`ready-for-merge` only: updating a branch an agent is still working on can diverge from its unpushed commits.
- **Token.** A short-lived GitHub App token (contents and pull requests: write). With `GITHUB_TOKEN`, CI on the updated head
  would wait for manual approval. A PAT would be tied to a person and live longer.
- **Key.** Secret `PR_UPDATER_PRIVATE_KEY` in the `pr-updater` environment, deployment branches restricted to `main`, so a
  workflow edited on a feature branch cannot read it. Variable `PR_UPDATER_APP_ID` is repository-level; the job is skipped without it.
- **Limits.** The App must not be able to bypass branch protection on `main`. Conflicting PRs still need their owner.

## Alternatives considered
- **Tooling only**: no gate change, but a QA run per open PR per merge.
- **Prompt on every update** (decision #48 option a): no settings change, but the executive approves a prompt per PR per merge.
- **GitHub merge queue**: auto-update and CI on the merged result, but it does not solve verdict binding and changes how the executive merges.
- **Patch-text fingerprint** (`gh pr diff`): simpler, but unrelated changes to `main` shift hunk headers and cause false invalidations.
- **Do nothing**: the executive keeps updating branches by hand.

## Consequences
- Task P0 (issue #46) changes `pr_ready.py`, adds `scripts/update_pr.py`, the allow rule, the verdict format in
  `docs/process/agent-protocol.md` and the qa-reviewer definition. Until P0 merges, branch updates still need the executive and QA
  re-reviews every new SHA.
- P0 also amends every place that says a push invalidates QA or lists the allowed scripts: `CLAUDE.md` (workflow steps 6 and 7),
  `docs/process/definition-of-done.md` item 6, `docs/process/agent-protocol.md` (the "No pushes after QA approval" bullet, the QA
  verdict section, and the "Make input and permissions" section that lists allowed scripts), `docs/MASTER_PLAN.md` (workflow step 7
  and the gate bullet), and a note "amended by ADR-0004" in ADR-0001's merge safety model that covers both the QA binding and its
  sentence about denied write-method `gh api` calls.
- QA must write `QA-Diff` on every verdict. The fingerprint is computed by the same function the gate uses, so reviewer and gate agree.

## Review
Revisit after the first five carry-overs or the first incident where a carried-over PR broke `main`.
