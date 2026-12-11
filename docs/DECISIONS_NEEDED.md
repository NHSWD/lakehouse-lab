# Decisions needed (executive queue)

Each item: context, options, Staff Engineer recommendation.

## D1: Harden the M0 gate and settings (QA verdict on PR #2: CHANGES_REQUESTED): RESOLVED
Resolved by PR #6 (`bugfix/harden-gate-and-settings`, issue #5, executive-authorised, tightening only to `.claude/settings.json`):
trusted-author QA verdicts (B1), narrowed allow rules and extended denies (B2a, N7), validated `PR`/`BASE` and doctor args (B2b),
required checks must be `success` and the latest run per check wins (N1, N2), one stack lock for all worktrees (N5).
Full QA list: https://github.com/NHSWD/lakehouse-lab/pull/2#issuecomment-7622474252. Not covered: N3, N4, N6, N8 (non-blocking).

## D2: Branch protection on `main` does not match ADR-0001: RESOLVED
The executive enabled branch protection on `main`: 1 approving review, dismiss stale approvals, approval of the last push, required
checks `conventions` and `lint-test`, force-push and deletion blocked, `enforcement_level` non_admins.

## D3: Merge ordering
PR #2 merged before QA/`make pr-ready`. Nothing currently forces QA first; D2 would. Not an agent action: noted for the record.
