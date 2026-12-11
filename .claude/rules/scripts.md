---
paths:
  - "scripts/**"
  - "tests/unit/**"
---

- Scripts are stdlib-only Python 3. Do not add third-party imports.
- Scripts that take user input (PR number, BASE, PROFILES) validate it with an allow-list before use, and call
  subprocess with an argv list and `shell=False`. Mirror the `case` guards in the Makefile.
- A script an agent may run unattended needs a matching `Bash(python3 scripts/<name>.py *)` allow entry in
  `.claude/settings.json`. Do not widen the existing entries.
- Every script change comes with a test in `tests/unit/`. Run one file with `uv run pytest tests/unit/test_x.py -q`.
