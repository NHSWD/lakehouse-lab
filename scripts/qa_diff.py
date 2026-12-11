#!/usr/bin/env python3
"""Print the `QA-Diff:` verdict line for QA: `python3 scripts/qa_diff.py <pr-number> <reviewed-head-sha>`.

Read-only (GET only, see prdiff.py), same fingerprint code as the gate. Prints nothing and exits non-zero unless the
head read before and after paginating the files is identical AND equals the SHA QA reviewed (ADR-0004 section 3).
"""

from __future__ import annotations

import subprocess
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import prdiff  # noqa: E402


def compute(get, owner: str, repo: str, n: int, reviewed: str) -> str:
    head, _base, _pull = prdiff.pin(get, owner, repo, n)
    if head != reviewed:
        raise prdiff.Refuse(f"pulls/{n} head is {head[:8]}, not the reviewed {reviewed[:8]}: omit QA-Diff or re-review")
    return prdiff.diff_for_head(get, owner, repo, n, head)


def main(argv: list[str]) -> int:
    if len(argv) != 3 or not argv[1].isascii() or not argv[1].isdigit() or not prdiff.SHA_RE.fullmatch(argv[2]):
        print("usage: qa_diff.py <pr-number> <40-char reviewed head sha>")
        return 2
    try:
        owner, repo = prdiff.repo_slug()
        fp = compute(prdiff.gh_get, owner, repo, int(argv[1]), argv[2])
    except (prdiff.Refuse, subprocess.CalledProcessError, KeyError, ValueError) as e:
        print(f"no QA-Diff: {e}", file=sys.stderr)
        return 1
    print(f"QA-Diff: {fp}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
