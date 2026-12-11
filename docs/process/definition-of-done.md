# Definition of done

A PR is done when:
1. `make check` (ruff + pytest) passes locally and CI is green on the latest commit.
2. Commits, branch and title follow ADR-0001; every commit has an `Agent:` trailer.
3. Every acceptance criterion in the linked issue is ticked in the PR body **with evidence** (test name, command output, or screenshot).
4. Docs/runbook updated, or `N/A:` with a real justification.
5. RAM impact stated (use "None" only when nothing runs in Docker).
6. QA verdict `APPROVED` on the latest commit SHA, `qa:approved` label present.
7. No unresolved review threads, no open `blocker` issues referencing the PR.
