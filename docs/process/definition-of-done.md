# Definition of done

A PR is done when:
1. `make check` (ruff + pytest) passes locally and CI is green on the latest commit.
2. Commits, branch and title follow ADR-0001; every commit has an `Agent:` trailer.
3. Every acceptance criterion in the linked issue is ticked in the PR body **with evidence** (test name, command output, or screenshot).
4. Docs/runbook updated, or `N/A:` with a real justification.
5. RAM impact stated (use "None" only when nothing runs in Docker).
6. QA verdict `APPROVED` on the latest commit SHA, `qa:approved` label present. A verdict on an older SHA also counts when only merges of the base
   branch followed it and the PR's changed-file fingerprint (`QA-Diff`) is unchanged (ADR-0004); any authored commit needs a re-review.
7. No unresolved review threads, no open `blocker` issues referencing the PR.

Docs-only PRs (only `docs/**` or `*.md`): items 1-3 and 6 still apply; item 5 is `None`; QA does the light review (no Docker stack, no e2e).
