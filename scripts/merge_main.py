#!/usr/bin/env python3
"""Merge origin/main into the CURRENT feature branch: `python3 scripts/merge_main.py merge|abort` (issue #65).

`Bash(git merge:*)` stays denied (a deny outranks an allow), so this wrapper is the only way an agent merges, and it is
allow-listed as `Bash(python3 scripts/merge_main.py *)`. `run_git()` is the single gate: it runs only the argv in
WRITE (the three mutating commands) and READ (read-only introspection), with shell=False, a fixed argv (no user input
reaches git, no refspecs, no `-c`) and an environment stripped of every GIT_* variable. It never pushes.

Trust model (same as the other allow-listed scripts): the repository's own config and hooks are trusted. A malicious
repo-local `.git/config` (core.fsmonitor, remote.origin.uploadpack, ...) or hook can run code on any git command, and
cannot be prevented from here; the executed surface is kept to the commands below. Only GIT_* is scrubbed. Also able
to run code: a global gitconfig under HOME/XDG_CONFIG_HOME (core.fsmonitor), a fake `git` earlier on PATH,
PYTHONPATH/sitecustomize, SSH_ASKPASS, and core.hooksPath pointing into a tracked directory (hooks from repository
content). `.gitattributes` alone runs nothing: a `merge=` driver executes only if a driver is defined in config.
"""

from __future__ import annotations

import os
import subprocess
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import conventions  # noqa: E402

FETCH = ("git", "fetch", "origin")
# Fully qualified: the short name `origin/main` can resolve to a local branch or a tag of that name first.
MERGE = ("git", "merge", "--no-edit", "refs/remotes/origin/main")
ABORT = ("git", "merge", "--abort")
WRITE = frozenset({FETCH, MERGE, ABORT})
BRANCH = ("git", "symbolic-ref", "--short", "-q", "HEAD")
DEFAULT = ("git", "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD")
STATUS = ("git", "status", "--porcelain")
MERGE_HEAD = ("git", "rev-parse", "-q", "--verify", "MERGE_HEAD")
READ = frozenset({BRANCH, DEFAULT, STATUS, MERGE_HEAD})
UNMERGED = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})


class Refuse(Exception):
    pass


def clean_env(environ=None) -> dict[str, str]:
    """Drop every GIT_* variable (GIT_DIR, GIT_WORK_TREE, GIT_EXEC_PATH, GIT_SSH_COMMAND, GIT_CONFIG_*, ...)."""
    env = {k: v for k, v in (os.environ if environ is None else environ).items() if not k.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_MERGE_AUTOEDIT="no", LC_ALL="C")
    return env


def run_git(argv: tuple[str, ...]) -> subprocess.CompletedProcess:
    """The single gate: only the fixed argv tuples above are ever executed."""
    if not isinstance(argv, tuple) or (argv not in WRITE and argv not in READ):
        raise Refuse(f"refused: {list(argv)} is not an allowed git command")
    return subprocess.run(list(argv), shell=False, capture_output=True, text=True, env=clean_env())


def _out(argv) -> str:
    r = run_git(argv)
    return r.stdout.strip() if r.returncode == 0 else ""


def current_branch() -> str:
    name = _out(BRANCH)
    if not name:
        raise Refuse("detached HEAD or not a git worktree: not touching it")
    default = _out(DEFAULT).removeprefix("origin/") or "main"
    if name in (default, "main"):
        raise Refuse(f"{name!r} is the default branch: refusing")
    problems = conventions.check_branch(name)
    if problems:
        raise Refuse("; ".join(problems))
    return name


def merge_in_progress() -> bool:
    return run_git(MERGE_HEAD).returncode == 0


def status_lines() -> list[str]:
    r = run_git(STATUS)
    if r.returncode != 0:
        raise Refuse("git status failed")
    return [ln for ln in r.stdout.splitlines() if ln]


def conflicts() -> list[str]:
    return [ln[3:] for ln in status_lines() if ln[:2] in UNMERGED]


def merge() -> int:
    branch = current_branch()
    if merge_in_progress():
        raise Refuse("a merge is already in progress: resolve it and commit, or run `merge_main.py abort`")
    if status_lines():
        raise Refuse("worktree is not clean: commit or stash first")
    for step in (FETCH, MERGE):
        r = run_git(step)
        sys.stdout.write(r.stdout)
        sys.stderr.write(r.stderr)
        if r.returncode != 0:
            if step is MERGE and merge_in_progress():
                files = conflicts()
                print(f"CONFLICT merging origin/main into {branch}; merge left in progress. Conflicting files:")
                for f in files:
                    print(f"  {f}")
                print(
                    "Resolve, `git add` them, `git commit` (no --amend), then push normally; or `merge_main.py abort`."
                )
            else:
                print(f"error: {' '.join(step)} failed", file=sys.stderr)
            return 1
    print(f"merged origin/main into {branch}; review, run make check, then push (never to main).")
    return 0


def abort() -> int:
    current_branch()
    if not merge_in_progress():
        raise Refuse("no merge in progress: nothing to abort")
    r = run_git(ABORT)
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    return r.returncode


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("merge", "abort"):
        print("usage: merge_main.py merge|abort", file=sys.stderr)
        return 2
    try:
        return merge() if argv[1] == "merge" else abort()
    except Refuse as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
