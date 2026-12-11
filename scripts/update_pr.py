#!/usr/bin/env python3
"""Update a PR branch with its base: `make update-pr PR=<n>` / `python3 scripts/update_pr.py <n>` (ADR-0004 section 1).

The ONLY write this script can make is
    PUT /repos/{owner}/{repo}/pulls/{n}/update-branch   with the single field expected_head_sha
(GitHub creates the merge commit server-side). Everything else it does is a GET on PR, commit, branch or compare data.
`request()` rejects any other method, endpoint or field before a process is started.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import conventions  # noqa: E402
import prdiff  # noqa: E402

UPDATE_RE = re.compile(r"repos/(?!\.{1,2}/)[A-Za-z0-9_.-]+/(?!\.{1,2}/)[A-Za-z0-9_.-]+/pulls/[0-9]+/update-branch")


class Rejected(Exception):
    pass


def _run(argv: list[str]) -> str:
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout


def request(method: str, path: str, fields: dict | None = None, run=_run):
    """The single gate to GitHub. GET: prdiff.READ_RE endpoints. PUT: exactly update-branch + expected_head_sha."""
    fields = fields or {}
    if method == "GET" and not fields and prdiff.is_read_path(path):
        return json.loads(run(["gh", "api", path]))
    if (
        method == "PUT"
        and UPDATE_RE.fullmatch(path)
        and list(fields) == ["expected_head_sha"]
        and prdiff.SHA_RE.fullmatch(str(fields["expected_head_sha"]))
    ):
        out = run(["gh", "api", "-X", "PUT", path, "-f", f"expected_head_sha={fields['expected_head_sha']}"])
        return json.loads(out) if out.strip() else {}
    raise Rejected(f"refused: {method} {path} {sorted(fields)}")


def check_head_branch(get, owner: str, repo: str, pull: dict) -> None:
    """update-branch merges the base INTO the head branch, so the head must be a plain same-repo feature branch."""
    head_repo = (pull["head"].get("repo") or {}).get("full_name")
    if head_repo != f"{owner}/{repo}":
        raise prdiff.Refuse(f"head is in {head_repo!r}, not {owner}/{repo} (fork or deleted repo): not updating")
    ref = pull["head"]["ref"]
    default = get(f"repos/{owner}/{repo}")["default_branch"]
    if ref in (default, "main"):
        raise prdiff.Refuse(f"head branch {ref!r} is the default branch: not updating")
    problems = conventions.check_branch(ref)
    if problems:
        raise prdiff.Refuse("; ".join(problems))


def update(n: int, owner: str, repo: str, run=_run) -> str:
    def get(path):
        return request("GET", path, run=run)

    head, tip, pull = prdiff.pin(get, owner, repo, n)
    if pull["state"] != "open":
        return f"PR #{n} is {pull['state']}: nothing to update"
    check_head_branch(get, owner, repo, pull)
    if tip is None:
        raise prdiff.Refuse("base branch name outside the supported characters")
    behind = get(f"repos/{owner}/{repo}/compare/{tip}...{head}")["behind_by"]
    if not behind:
        return f"PR #{n} is already up to date with {pull['base']['ref']}"
    resp = request("PUT", f"repos/{owner}/{repo}/pulls/{n}/update-branch", {"expected_head_sha": head}, run=run)
    return f"PR #{n}: update requested at head {head[:8]} ({behind} behind): {resp.get('message', 'accepted')}"


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not argv[1].isascii() or not argv[1].isdigit():
        print("usage: update_pr.py <pr-number>   (make update-pr PR=<n>)")
        return 2
    try:
        owner, repo = prdiff.repo_slug()
        print(update(int(argv[1]), owner, repo))
    except (prdiff.Refuse, Rejected, KeyError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:
        print(f"error: gh failed: {(e.stderr or '').strip()}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
