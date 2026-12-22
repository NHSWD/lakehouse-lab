# ADR-0001: Tooling and engineering conventions

- Status: accepted
- Tag: **team** (the commit/branch convention replaces a detail of the master plan at the executive's explicit request)
- Date: 2026-12-11
- Deciders: executive (conventions), Staff Engineer (tooling)

## Context
M0 needs one set of conventions every agent follows and the gate can check mechanically. The master plan named branches
`agent/<role>/<issue>`; the executive replaced that scheme with open standards.

## Decision

### Commits: Conventional Commits 1.0.0
`<type>[(scope)][!]: <description>`, with types `feat fix docs style refactor perf test build ci chore revert`; a blank line
before any body; breaking changes via `!` or a `BREAKING CHANGE:` footer.
**Agent attribution** is a git trailer on every agent commit: `Agent: <role>` where role is one of the seven agents
(`staff-engineer researcher platform-engineer data-engineer governance-engineer ai-engineer qa-reviewer`). Exactly one trailer per commit.

### Branches: Conventional Branch
`<type>/<description>` with type in `feature bugfix hotfix release chore`; description is lowercase `a-z0-9`, words joined by single
hyphens (dots allowed), no leading/trailing/consecutive separators. `main` is the only unprefixed branch.
Examples: `feature/make-doctor`, `chore/m0-bootstrap`. This **replaces** `agent/<role>/<issue>`: the role is carried by
the `agent:<role>` issue/PR label and the `Agent:` trailer, the issue by `Closes #n` in the PR body.

### PR titles
Also Conventional Commits subjects (they become the squash-merge commit).

### Enforcement
| Where | What |
|---|---|
| `scripts/conventions.py` | the single implementation (Python, unit-tested) |
| CI job `conventions` | branch name, PR title, every non-merge commit on the PR; `Agent:` trailer required when the PR carries an `agent:*` label |
| `make pr-ready` | same checks, with the `Agent:` trailer **always** required |
| `make conventions` | local check before pushing |

### Tooling
Python as set in `.python-version` (3.14 since #343), uv (locked, `uv sync --frozen`), ruff (lint + format), pytest; GNU Make as the command surface; dev scripts prefer the
stdlib; third-party packages are allowed when they clearly simplify the code (executive decision 2026-12-14, amended
into this ADR 2026-12-16). Docker images will be pinned and multi-arch (arm64 first) when the stack arrives (ADR-0002).

### Merge safety model
Agents push through a bot account using a **classic PAT with `repo` and `workflow` scopes** (the repo is not owned by the bot, so a
fine-grained PAT cannot be scoped to it; `workflow` is required to push `.github/workflows/*`). A classic PAT cannot withhold merge
rights, so "agents never merge" is enforced by layers: the bot is only a Write collaborator, `main` branch protection requires
checks plus an approving review from the executive, and `.claude/settings.json` denies `gh pr merge`, approvals (any flag order), `gh api` merge/ref/write-method calls, pushes to `main`
(including refspecs) and force/delete pushes. There is no `git push` allow rule, so pushes prompt; allow rules for `make` are exact strings without `*` (the Makefile validates input against shell injection, but cannot stop Make-level
`$(shell ...)` expansion, so any argument must prompt) and `uv` is limited to `sync`, `run ruff`, `run pytest` (amended by the D1 hardening, issue #5). QA verdicts are bound to the head SHA, so any later push
invalidates approval, and only comments by an `OWNER`, `MEMBER` or `COLLABORATOR` count as verdicts.

> **Amended by ADR-0004.** (1) The QA binding: a verdict on an older commit is still accepted when the PR side since then is merge-only
> and the changed files' blobs are unchanged (`QA-Diff` fingerprint, CI green on the new head); any authored push still invalidates it.
> (2) The sentence about denied write-method `gh api` calls stays true for direct calls (no deny was removed or narrowed), with one
> exception by design: `python3 scripts/update_pr.py *` and the read-only `python3 scripts/qa_diff.py *` are allowed, and `update_pr.py`
> can call only `PUT .../pulls/{n}/update-branch` (plus GETs on PR, commit, branch and compare data).

The permission list is a guardrail against accidents, **not a security boundary**: allows such as `git log:*`/`git status:*` can be
chained into command execution and `make test` runs agent-written code. The real boundary is GitHub-side branch protection (D2), the
bot's Write-only role, and the executive's review.

## Consequences
- Branch/commit names no longer reveal the role at a glance; use the label or `git log --format='%(trailers:key=Agent)'`.
- Squash-merge is the recommended merge method so the PR title is the single `main` commit.
- A QA verdict comment is not cryptographically authenticated between agents (same bot account posts it). Accepted for a single-operator lab; revisit if more accounts are added. Third parties on the public repo cannot forge one: the gate filters on `authorAssociation`.
- Every `git push` asks for approval; this is deliberate friction.
