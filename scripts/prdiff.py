"""Shared, READ-ONLY GitHub helpers for the QA carry-over (ADR-0004 section 3).

Used by the gate (`pr_ready.py`), by QA (`qa_diff.py`) and by `update_pr.py` (reads only). Every request goes through
`gh_get`, which sends GET only and only for the endpoint shapes in `READ_RE`; anything else raises `Refuse`.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess

MAX_FILES = 3000  # GitHub caps pulls/{n}/files at 3000 entries; a full list means "maybe truncated"
PER_PAGE = 100
MAX_CHAIN = 250
SHA = r"[0-9a-f]{40}"
SEG = r"(?!\.{1,2}(?:/|\Z))[A-Za-z0-9_.-]+"
# A branch name; a `/protection` segment is refused because it reads as the branch protection endpoint
REF = r"(?![A-Za-z0-9_./-]*/protection(?:/|\Z))[A-Za-z0-9_][A-Za-z0-9_./-]*"
SHA_RE = re.compile(SHA)
BAD_NAME_CHARS = re.compile(r"[\x00-\x20\x7f]")  # spaces and control characters make fingerprint lines ambiguous
BASE_REF_RE = re.compile(REF)
READ_RE = re.compile(
    rf"repos/{SEG}/{SEG}(?:/(?:pulls\?state=open&per_page=100|pulls/[0-9]+|pulls/[0-9]+/files(?:\?per_page=[0-9]{{1,3}}&page=[0-9]{{1,2}})?"
    rf"|commits/{SHA}|compare/{SHA}\.\.\.{SHA}|branches/{REF}))?"
)


class Refuse(Exception):
    """The carry-over (or the QA-Diff) must not be produced; the message says why."""


def is_read_path(path: str) -> bool:
    return bool(READ_RE.fullmatch(path)) and ".." not in path.replace("...", "")


def gh_get(path: str):
    """GET one allow-listed endpoint through `gh api` (no method flag, no fields, no shell)."""
    if not is_read_path(path):
        raise Refuse(f"endpoint not allowed: {path!r}")
    out = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def repo_slug() -> tuple[str, str]:
    out = subprocess.run(["gh", "repo", "view", "--json", "owner,name"], check=True, capture_output=True, text=True)
    repo = json.loads(out.stdout)
    return repo["owner"]["login"], repo["name"]


def fingerprint_lines(files: list[dict]) -> list[str]:
    lines = []
    for f in files:
        name, status, sha = f.get("filename"), f.get("status"), f.get("sha")
        if not (name and status and sha):
            raise Refuse(f"file entry without status/filename/sha: {f.get('filename')!r}")
        if BAD_NAME_CHARS.search(name) or BAD_NAME_CHARS.search(f.get("previous_filename") or ""):
            raise Refuse("file name with a space or control character: fingerprint would be ambiguous")
        lines.append((name, f"{status} {f.get('previous_filename') or '-'} {name} {sha}"))
    return [line for _, line in sorted(lines)]


def fingerprint(files: list[dict]) -> str:
    """sha256 over `<status> <previous_filename or -> <filename> <sha>` lines sorted by path (one per line)."""
    text = "".join(line + "\n" for line in fingerprint_lines(files))
    return hashlib.sha256(text.encode()).hexdigest()


def list_files(get, owner: str, repo: str, n: int) -> list[dict]:
    files: list[dict] = []
    for page in range(1, MAX_FILES // PER_PAGE + 2):
        batch = get(f"repos/{owner}/{repo}/pulls/{n}/files?per_page={PER_PAGE}&page={page}")
        files += batch
        if len(files) >= MAX_FILES:
            raise Refuse(f"{len(files)} changed files: list may be truncated at {MAX_FILES}, no carry-over")
        if len(batch) < PER_PAGE:
            return files
    raise Refuse("too many pages of changed files")


def pin(get, owner: str, repo: str, n: int) -> tuple[str, str | None, dict]:
    """Step 1: read pulls/{n} once. Returns (head sha H, base branch tip B, the pulls/{n} object).

    B is None when the base branch name is outside the allow-listed shape: callers must then not carry over."""
    pull = get(f"repos/{owner}/{repo}/pulls/{n}")
    head = pull["head"]["sha"]
    base_ref = pull["base"]["ref"]
    tip = None
    if BASE_REF_RE.fullmatch(base_ref) and ".." not in base_ref:
        tip = get(f"repos/{owner}/{repo}/branches/{base_ref}")["commit"]["sha"]
    if not (SHA_RE.fullmatch(head) and (tip is None or SHA_RE.fullmatch(tip))):
        raise Refuse("unexpected head/base SHA from the API")
    return head, tip, pull


def diff_for_head(get, owner: str, repo: str, n: int, head: str) -> str:
    """Steps 2-3: paginate the files, then re-read pulls/{n}; the head must still be `head`."""
    fp = fingerprint(list_files(get, owner, repo, n))
    again = get(f"repos/{owner}/{repo}/pulls/{n}")["head"]["sha"]
    if again != head:
        raise Refuse(f"head moved while reading the file list ({head[:8]} -> {again[:8]}); run again")
    return fp


def verify_chain(get, owner: str, repo: str, head: str, qa_commit: str, base_tip: str) -> None:
    """Step 4: the PR side since `qa_commit` is merge-only, and what the merges bring in is already on the base."""
    cur = head
    for _ in range(MAX_CHAIN):
        if cur == qa_commit:
            return
        commit = get(f"repos/{owner}/{repo}/commits/{cur}")
        parents = [p["sha"] for p in commit["parents"]]
        if len(parents) < 2:
            raise Refuse(f"commit {cur[:8]} after the reviewed one is not a merge (authored change)")
        for extra in parents[1:]:
            rel = get(f"repos/{owner}/{repo}/compare/{extra}...{base_tip}")["status"]
            if rel not in ("ahead", "identical"):
                raise Refuse(f"merge {cur[:8]} brings in {extra[:8]}, which is not on the base branch")
        cur = parents[0]
    raise Refuse(f"reviewed commit not found within {MAX_CHAIN} first-parent steps")
