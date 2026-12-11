#!/usr/bin/env python3
"""Ready-for-merge gate: `make pr-ready PR=<n>`.

A PR is ready only if EVERY check passes (docs/process/agent-protocol.md, plan step 6).
Read-only: it never merges, approves or edits anything.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import conventions  # noqa: E402
import prdiff  # noqa: E402

REQUIRED_CHECKS = ("conventions", "lint-test", "budget-smoke")
# Only verdicts from people with write access count: the repo is public, anyone can comment.
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
QA_VERDICT_RE = re.compile(r"^QA-Verdict:\s*(?P<verdict>[A-Z_]+)\s*$", re.MULTILINE)
QA_COMMIT_RE = re.compile(r"^QA-Commit:\s*(?P<sha>[0-9a-f]{40})\s*$", re.MULTILINE)
QA_DIFF_RE = re.compile(r"^QA-Diff:\s*(?P<fp>[0-9a-f]{64})\s*$", re.MULTILINE)
CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[(?P<mark>[ xX])\]\s+(?P<text>.+)$")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
REQUIRED_SECTIONS = ("What changed", "Acceptance criteria", "How it was tested", "Docs touched", "RAM impact")


@dataclass
class Result:
    name: str
    ok: bool
    detail: str = ""


def sh(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def gh_json(*args: str):
    return json.loads(sh("gh", *args))


def sections(body: str) -> dict[str, str]:
    """Split a markdown body on '## ' headings, dropping HTML comments (template hints)."""
    body = HTML_COMMENT_RE.sub("", body or "")
    out: dict[str, str] = {}
    current = None
    for line in body.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            out[current] = ""
        elif current is not None:
            out[current] += line + "\n"
    return {k: v.strip() for k, v in out.items()}


def checkboxes(text: str) -> list[tuple[bool, str]]:
    return [(m["mark"] in "xX", m["text"].strip()) for line in text.splitlines() if (m := CHECKBOX_RE.match(line))]


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.split("Evidence:")[0]).strip(" -—:").lower()


def check_ci(pr: dict) -> Result:
    rollup = pr.get("statusCheckRollup") or []
    state: dict[str, str] = {}
    started: dict[str, str] = {}
    for c in rollup:
        name = c.get("name") or c.get("context")
        # duplicate runs per name (re-runs, cancelled runs): the latest start wins; ties go to later entries
        # a run with no startedAt (queued/pending) is the newest, never hidden behind an older success
        when = c.get("startedAt") or "\uffff"
        if name in started and when < started[name]:
            continue
        started[name] = when
        if c.get("__typename") == "StatusContext":
            state[name] = "success" if c.get("state") == "SUCCESS" else str(c.get("state")).lower()
        elif c.get("status") != "COMPLETED":
            state[name] = "pending"
        else:
            state[name] = str(c.get("conclusion")).lower()
    missing = [n for n in REQUIRED_CHECKS if n not in state]
    # a required check that was skipped or neutral verified nothing, so it must be a real success
    bad = {
        n: s for n, s in state.items() if s != "success" and (n in REQUIRED_CHECKS or s not in {"skipped", "neutral"})
    }
    if missing or bad:
        return Result("CI green on latest commit", False, f"missing={missing} failing/pending={bad}")
    return Result("CI green on latest commit", True, ", ".join(sorted(state)))


def check_up_to_date(pr: dict, behind_by: int) -> Result:
    base = pr["baseRefName"]
    if behind_by:
        return Result("branch up to date with base", False, f"{behind_by} commit(s) behind {base}")
    note = "" if base == "main" else f" (stacked on {base}, not main: retarget after the base merges)"
    return Result("branch up to date with base", True, f"base {base}{note}")


def check_qa(pr: dict, carry=None) -> Result:
    """`carry(qa_commit, qa_diff) -> (ok, detail)` decides ADR-0004 carry-over; None means it is unavailable."""
    name = "QA APPROVED on latest commit SHA"
    head = pr["headRefOid"]
    labels = {label["name"] for label in pr["labels"]}
    verdicts = [
        (QA_VERDICT_RE.search(c["body"]), QA_COMMIT_RE.search(c["body"]), QA_DIFF_RE.search(c["body"]))
        for c in pr["comments"]
        if QA_VERDICT_RE.search(c["body"]) and c.get("authorAssociation") in TRUSTED_ASSOCIATIONS
    ]
    if not verdicts:
        return Result(name, False, "no QA verdict comment from an OWNER/MEMBER/COLLABORATOR")
    verdict, commit, diff = verdicts[-1]
    if verdict["verdict"] != "APPROVED":
        return Result(name, False, f"latest QA verdict is {verdict['verdict']}")
    carried = ""
    if not commit or commit["sha"] != head:
        seen = commit["sha"][:8] if commit else "none"
        stale = f"stale: QA approved {seen}, head is {head[:8]}; re-review needed"
        if not (commit and diff and carry):
            return Result(name, False, stale + ("" if diff else " (verdict has no QA-Diff, no carry-over)"))
        ok, why = carry(commit["sha"], diff["fp"])
        if not ok:
            return Result(name, False, f"{stale} (carry-over refused: {why})")
        carried = f" (carried over from {seen}: {why})"
    if "qa:approved" not in labels:
        return Result(name, False, "verdict OK but `qa:approved` label missing")
    return Result(name, True, f"approved {head[:8]}{carried}")


def check_threads(threads: list[dict], blockers: list[dict], pr_number: int) -> list[Result]:
    open_threads = [t for t in threads if not t["isResolved"]]
    linked = [b["number"] for b in blockers if re.search(rf"#{pr_number}\b", b.get("body") or "")]
    return [
        Result("no unresolved review threads", not open_threads, f"{len(open_threads)} unresolved"),
        Result("no open blocker issues linked", not linked, f"open blockers: {linked}" if linked else ""),
    ]


def check_conventions(pr: dict) -> Result:
    problems = conventions.check_branch(pr["headRefName"]) + conventions.check_title(pr["title"])
    for c in pr["commits"]:
        msg = c["messageHeadline"] + "\n\n" + (c.get("messageBody") or "")
        if c["messageHeadline"].startswith("Merge "):  # merge commits carry no conventions
            continue
        problems += [f"{c['oid'][:8]}: {p}" for p in conventions.check_commit(msg, require_agent=True)]
    return Result("Conventional Commits/Branch + Agent trailer", not problems, "; ".join(problems))


def check_template(pr: dict, issues: list[dict]) -> list[Result]:
    secs = sections(pr["body"])
    results = []
    empty = [s for s in REQUIRED_SECTIONS if not secs.get(s)]
    results.append(Result("PR template complete", not empty, f"empty/missing sections: {empty}" if empty else ""))

    if not issues:
        results.append(Result("acceptance criteria ticked with evidence", False, "no linked issue (use 'Closes #n')"))
    else:
        wanted = [text for i in issues for _, text in checkboxes(sections(i["body"]).get("Acceptance criteria", ""))]
        have = checkboxes(secs.get("Acceptance criteria", ""))
        problems = []
        if not wanted:
            problems.append("linked issue has no acceptance criteria")
        for crit in wanted:
            match = [(ok, t) for ok, t in have if norm(t) == norm(crit) or norm(crit) in norm(t)]
            if not match:
                problems.append(f"not in PR: {crit[:50]!r}")
                continue
            ok, text = match[0]
            evidence = text.split("Evidence:", 1)[1].strip() if "Evidence:" in text else ""
            if not ok:
                problems.append(f"unticked: {crit[:50]!r}")
            elif len(evidence) < 5:
                problems.append(f"no evidence: {crit[:50]!r}")
        results.append(Result("acceptance criteria ticked with evidence", not problems, "; ".join(problems)))

    docs = secs.get("Docs touched", "")
    na = re.match(r"(?i)^n/?a\b[:\s—-]*(?P<why>.*)$", docs)
    docs_ok = bool(docs) and (not na or len(na["why"].split()) >= 3)
    results.append(Result("docs/runbook updated or N/A justified", docs_ok, "" if docs_ok else f"got {docs[:60]!r}"))
    return results


def evaluate(pr, threads, blockers, issues, behind_by, carry=None) -> list[Result]:
    state_ok = pr["state"] == "OPEN" and not pr["isDraft"]
    return [
        Result("PR is open and not a draft", state_ok, f"state={pr['state']} draft={pr['isDraft']}"),
        check_conventions(pr),
        check_ci(pr),
        check_up_to_date(pr, behind_by),
        check_qa(pr, carry),
        *check_threads(threads, blockers, pr["number"]),
        *check_template(pr, issues),
    ]


THREADS_QUERY = """query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){
pullRequest(number:$n){reviewThreads(first:100){nodes{isResolved}}}}}"""


def make_carry(get, owner: str, repo: str, n: int, head: str, base_tip: str):
    """Carry-over decision for the pinned head H and base tip B (ADR-0004 section 3)."""

    if base_tip is None:
        return lambda qa_commit, qa_diff: (False, "base branch name outside the supported characters")

    def carry(qa_commit: str, qa_diff: str) -> tuple[bool, str]:
        try:
            if prdiff.diff_for_head(get, owner, repo, n, head) != qa_diff:
                return False, "QA-Diff does not match the files at the current head"
            prdiff.verify_chain(get, owner, repo, head, qa_commit, base_tip)
        except prdiff.Refuse as e:
            return False, str(e)
        return True, "same file blobs, only base merges since"

    return carry


def gather(n: int, get=prdiff.gh_get):
    owner, name = prdiff.repo_slug()
    head, base_tip, _ = prdiff.pin(get, owner, name, n)  # H and B are pinned once per run
    pr = gh_json(
        "pr",
        "view",
        str(n),
        "--json",
        "number,state,isDraft,title,body,headRefName,headRefOid,baseRefName,labels,comments,"
        "commits,statusCheckRollup,closingIssuesReferences",
    )
    if pr["headRefOid"] != head:
        raise SystemExit(f"head moved while gathering ({head[:8]} -> {pr['headRefOid'][:8]}); run again")
    q = gh_json("api", "graphql", "-f", f"query={THREADS_QUERY}", "-F", f"o={owner}", "-F", f"r={name}", "-F", f"n={n}")
    threads = q["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    if base_tip is None:  # unusual base name: no carry-over, behind_by from the PR's own base ref (as before)
        base = urllib.parse.quote(pr["baseRefName"], safe="")
        cmp_ = gh_json("api", f"repos/{owner}/{name}/compare/{base}...{head}")
    else:
        cmp_ = get(f"repos/{owner}/{name}/compare/{base_tip}...{head}")
    blockers = gh_json("issue", "list", "--label", "blocker", "--state", "open", "--json", "number,body")
    issues = [
        gh_json("issue", "view", str(i["number"]), "--json", "number,body") for i in pr["closingIssuesReferences"]
    ]
    return pr, threads, blockers, issues, cmp_["behind_by"], make_carry(get, owner, name, n, head, base_tip)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not argv[1].isdigit():
        print("usage: pr_ready.py <pr-number>   (make pr-ready PR=<n>)")
        return 2
    pr_number = int(argv[1])
    results = evaluate(*gather(pr_number))
    for r in results:
        print(f"{'PASS' if r.ok else 'FAIL'}  {r.name}" + (f"  [{r.detail}]" if r.detail else ""))
    failed = [r for r in results if not r.ok]
    print(
        f"\nPR #{pr_number}: "
        + ("READY for merge recommendation" if not failed else f"NOT READY ({len(failed)} failing)")
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
