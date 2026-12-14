#!/usr/bin/env python3
"""READ-ONLY conflict scan over open PRs: `python3 scripts/pr_conflicts.py` (run after each merge to main).

One line per open PR: `#<n> <head ref> behind_by=<k> <clean|behind|conflicting|unknown>`.
Exit 1 if any is conflicting or the scan fails (including 100 or more open PRs), 2 on bad usage or missing `gh`.
Every request is a GET through `prdiff.gh_get`'s allow-list (`prdiff.is_read_path`); nothing is ever written.
GitHub computes `mergeable` lazily, so `pulls/{n}` is re-read a few times (bounded) while it is null.
A fork head is flagged (`fork:<owner/repo>:<ref>`, behind_by=?) because its commits are not compared here.
"""

from __future__ import annotations

import subprocess
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import prdiff  # noqa: E402

POLLS = 4  # total reads of pulls/{n} while mergeable is null
DELAY = 2.0  # seconds between reads


def read_pull(get, owner: str, repo: str, n: int, sleep=time.sleep) -> dict:
    pull = get(f"repos/{owner}/{repo}/pulls/{n}")
    for _ in range(POLLS - 1):
        if pull.get("mergeable") is not None:
            break
        sleep(DELAY)
        pull = get(f"repos/{owner}/{repo}/pulls/{n}")
    return pull


def scan_one(get, owner: str, repo: str, n: int, tips: dict, sleep=time.sleep) -> tuple[str, str, str]:
    """Returns (head label, behind_by, state)."""
    pull = read_pull(get, owner, repo, n, sleep)
    head_repo = (pull["head"].get("repo") or {}).get("full_name")
    ref = pull["head"]["ref"]
    fork = head_repo != f"{owner}/{repo}"
    label = f"fork:{head_repo}:{ref}" if fork else ref
    behind = "?"
    base = pull["base"]["ref"]
    sha = pull["head"]["sha"]
    if not fork and prdiff.BASE_REF_RE.fullmatch(base) and ".." not in base and prdiff.SHA_RE.fullmatch(sha):
        if base not in tips:
            tips[base] = get(f"repos/{owner}/{repo}/branches/{base}")["commit"]["sha"]
        behind = get(f"repos/{owner}/{repo}/compare/{tips[base]}...{sha}")["behind_by"]
    mergeable = pull.get("mergeable")
    if mergeable is False or pull.get("mergeable_state") == "dirty":
        state = "conflicting"
    elif mergeable is None:
        state = "unknown"
    elif behind == "?":
        state = "unknown" if fork else "clean"
    else:
        state = "behind" if behind else "clean"
    return label, str(behind), state


def scan(get, owner: str, repo: str, sleep=time.sleep) -> list[str]:
    pulls = get(f"repos/{owner}/{repo}/pulls?state=open&per_page=100")
    if len(pulls) >= prdiff.PER_PAGE:
        raise prdiff.Refuse(f"{prdiff.PER_PAGE} or more open PRs: the list may be truncated, nothing scanned")
    lines, tips = [], {}
    for item in sorted(pulls, key=lambda p: p["number"]):
        n = item["number"]
        label, behind, state = scan_one(get, owner, repo, n, tips, sleep)
        lines.append(f"#{n} {label} behind_by={behind} {state}")
    return lines


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: pr_conflicts.py   (read-only, no arguments)", file=sys.stderr)
        return 2
    try:
        owner, repo = prdiff.repo_slug()
        lines = scan(prdiff.gh_get, owner, repo)
    except (prdiff.Refuse, KeyError, ValueError, TypeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:
        print(f"error: gh failed: {(e.stderr or '').strip()}", file=sys.stderr)
        return 1
    except FileNotFoundError:
        print("error: gh not found on PATH", file=sys.stderr)
        return 2
    print("\n".join(lines) if lines else "no open PRs")
    return 1 if any(line.endswith(" conflicting") for line in lines) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
