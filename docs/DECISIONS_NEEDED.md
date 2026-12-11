# Decisions needed (executive queue)

Each item: context, options, Staff Engineer recommendation.

## D1: Harden the M0 gate and settings (QA verdict on PR #2: CHANGES_REQUESTED)
PR #2 was merged before QA ran (2026-12-11 13:44Z), so QA's blockers are already on `main`:
- **B1**: `scripts/pr_ready.py` accepts a `QA-Verdict:` comment from any author. The repo is public, so anyone could forge an APPROVED verdict for the head SHA. Fix: only accept the bot login or OWNER/MEMBER/COLLABORATOR comments; add a test.
- **B2**: `.claude/settings.json` allow rules can bypass the deny rules: `git push origin feature/*` matches `feature/x:main` and `--force`; `make:*` plus the unquoted `$(PR)`/`$(BASE)` in the Makefile allows command injection; `uv:*` allows `uv run gh pr merge`.
- Notes: skipped/neutral required checks count as pass (N1), duplicate check runs resolve to the last (N2), `stack-lock` is per-worktree (N5), more deny-rule gaps (N7). Full list: https://github.com/NHSWD/lakehouse-lab/pull/2#issuecomment-7622474252
- **Options**: (a) one follow-up `fix(gate)` PR for B1+B2+N1+N2+N5 before more PRs go through the gate (recommended); (b) accept for now and fix later.
- Permission-settings changes need your explicit go-ahead; I have not touched `.claude/settings.json`.

## D2: Branch protection on `main` does not match ADR-0001
QA found `main` reports `protected: true` but required status checks are off and there are no rulesets. Whether a review is required is unverified (the bot may not read the protection endpoint). ADR-0001 and the plan assume checks plus your approving review. Only you can set this (bot has no admin). Recommendation: require `conventions` and `lint-test` plus one approving review.

## D3: Merge ordering
PR #2 merged before QA/`make pr-ready`. Nothing currently forces QA first; D2 would. Not an agent action: noted for the record.
