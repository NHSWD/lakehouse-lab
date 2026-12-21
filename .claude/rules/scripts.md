---
paths:
  - "scripts/**"
  - "tests/unit/**"
---

- Prefer the standard library. A third-party package is fine when it makes the code clearly simpler: add it with `uv add`, pin it,
  and say why in the PR. Scripts the Makefile runs with bare `python3` or `python3 -I` (`doctor`, `gen_env`, `budget`, `conventions`,
  `pr_ready`, `update_pr`, `k8s`) run before `make sync`, so they stay stdlib-only unless that Makefile line switches to `uv run`.
- Scripts that take user input (PR number, BASE, PROFILES) validate it with an allow-list before use, and call
  subprocess with an argv list and `shell=False`. Mirror the `case` guards in the Makefile.
- A script an agent may run unattended needs a matching `Bash(python3 scripts/<name>.py *)` allow entry in
  `.claude/settings.json`. Do not widen the existing entries,
  and update the expected list in `tests/unit/test_settings.py`, or it fails.
- Every script change comes with a test in `tests/unit/`. Run one file with `uv run pytest tests/unit/test_x.py -q`.
