#!/usr/bin/env python3
"""Enforce Conventional Commits 1.0.0, Conventional Branch and the Agent: trailer (ADR-0001).

Usage:
    conventions.py branch <name>
    conventions.py title <pr title>
    conventions.py commits <rev-range> [--require-agent]
"""

from __future__ import annotations

import re
import subprocess
import sys

ROLES = frozenset(
    {
        "staff-engineer",
        "researcher",
        "platform-engineer",
        "data-engineer",
        "governance-engineer",
        "ai-engineer",
        "qa-reviewer",
    }
)

CC_TYPES = ("feat", "fix", "docs", "style", "refactor", "perf", "test", "build", "ci", "chore", "revert")
CC_RE = re.compile(rf"^({'|'.join(CC_TYPES)})(\([a-z0-9][a-z0-9._-]*\))?(!)?: \S.*$")

# Conventional Branch: <type>/<description>; lowercase alphanumerics, single hyphens or dots,
# no leading/trailing/consecutive separators. `main` is the only unprefixed branch.
BRANCH_TYPES = ("feature", "bugfix", "hotfix", "release", "chore")
BRANCH_RE = re.compile(rf"^(?:main|(?:{'|'.join(BRANCH_TYPES)})/[a-z0-9]+(?:[-.][a-z0-9]+)*)$")

TRAILER_RE = re.compile(r"^Agent: (?P<role>[a-z-]+)\s*$", re.MULTILINE)


def check_branch(name: str) -> list[str]:
    if BRANCH_RE.match(name):
        return []
    return [
        f"branch {name!r} is not a valid Conventional Branch name: expected "
        f"<{'|'.join(BRANCH_TYPES)}>/<lowercase-hyphenated-description>"
    ]


def check_title(title: str) -> list[str]:
    if CC_RE.match(title.strip()):
        return []
    return [f"title {title!r} is not a Conventional Commits 1.0.0 subject: type(scope)!: description"]


def check_commit(message: str, *, require_agent: bool = False) -> list[str]:
    """Return problems with one full commit message (subject + body + trailers)."""
    lines = message.strip("\n").splitlines()
    subject = lines[0] if lines else ""
    problems = check_title(subject)
    if len(lines) > 1 and lines[1].strip():
        problems.append("blank line required between subject and body")
    roles = [m.group("role") for m in TRAILER_RE.finditer(message)]
    if require_agent and not roles:
        problems.append("missing 'Agent: <role>' trailer")
    for role in roles:
        if role not in ROLES:
            problems.append(f"unknown agent role {role!r} in Agent: trailer")
    if len(roles) > 1:
        problems.append("more than one Agent: trailer")
    return problems


def commit_messages(rev_range: str) -> list[tuple[str, str]]:
    out = subprocess.run(
        ["git", "log", "--no-merges", "--format=%H%x1f%B%x1e", rev_range],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    pairs = []
    for rec in out.split("\x1e"):
        if rec.strip():
            sha, _, body = rec.strip("\n").partition("\x1f")
            pairs.append((sha, body))
    return pairs


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] not in {"branch", "title", "commits"}:
        print(__doc__)
        return 2
    kind, target = argv[1], argv[2]
    if kind == "commits" and target.startswith("-"):  # the range goes to `git log`: refuse option-like values
        print(f"FAIL invalid commit range {target!r}: must not start with '-'")
        return 2
    if kind == "branch":
        problems = check_branch(target)
    elif kind == "title":
        problems = check_title(target)
    else:
        require = "--require-agent" in argv[3:]
        problems = [
            f"{sha[:8]}: {p}" for sha, msg in commit_messages(target) for p in check_commit(msg, require_agent=require)
        ]
    for p in problems:
        print(f"FAIL {p}")
    if not problems:
        print(f"OK   {kind} conventions")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
