"""ADR-0004: fingerprint, QA-Diff helper, gate carry-over and update_pr, all against a fake GitHub (no network)."""

import hashlib
import json
import re

import pytest

from scripts import pr_ready as p
from scripts import prdiff, qa_diff, update_pr

OWNER, REPO, N = "o", "r", 9


def h(i: int) -> str:
    return f"{i:040x}"


Q, S1, M1, B0, S2 = h(1), h(2), h(3), h(4), h(5)
FILES = [
    {"filename": "a.py", "status": "modified", "sha": "s1"},
    {"filename": "b.py", "status": "renamed", "previous_filename": "old.py", "sha": "s2"},
    {"filename": "c.py", "status": "removed", "sha": "s3"},
]


class Fake:
    """parents: sha -> [parents]. heads: successive values returned by pulls/{n}.head.sha (last one repeats)."""

    def __init__(self, parents, heads, tip, files=FILES):
        self.parents, self.heads, self.tip, self.files, self.calls = parents, list(heads), tip, files, []
        self.head_ref, self.head_repo, self.default_branch, self.base_ref = "feature/x", "o/r", "main", "main"

    def anc(self, a, b):  # a is an ancestor of (or equal to) b
        seen, todo = set(), [b]
        while todo:
            c = todo.pop()
            if c == a:
                return True
            if c not in seen:
                seen.add(c)
                todo += self.parents.get(c, [])
        return False

    def __call__(self, path):
        assert prdiff.is_read_path(path), path
        self.calls.append(path)
        if m := re.fullmatch(r"repos/o/r/pulls/9", path):
            head = self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]
            repo = {"full_name": self.head_repo} if self.head_repo else None
            return {
                "head": {"sha": head, "ref": self.head_ref, "repo": repo},
                "base": {"ref": self.base_ref},
                "state": "open",
            }
        if path == "repos/o/r":
            return {"default_branch": self.default_branch}
        if path.startswith("repos/o/r/branches/"):
            return {"commit": {"sha": self.tip}}
        if m := re.fullmatch(r"repos/o/r/pulls/9/files\?per_page=100&page=(\d+)", path):
            page = int(m[1])
            return self.files[(page - 1) * 100 : page * 100]
        if m := re.fullmatch(r"repos/o/r/commits/([0-9a-f]{40})", path):
            return {"parents": [{"sha": x} for x in self.parents[m[1]]]}
        if m := re.fullmatch(r"repos/o/r/compare/([0-9a-f]{40})\.\.\.([0-9a-f]{40})", path):
            a, b = m[1], m[2]
            st = "identical" if a == b else "ahead" if self.anc(a, b) else "behind" if self.anc(b, a) else "diverged"
            return {"status": st, "behind_by": sum(1 for c in self.parents if self.anc(c, a) and not self.anc(c, b))}
        raise AssertionError(path)


def graph():
    # B0 <- S1 (main squash). Q <- M1 (merge of S1 into the PR). main tip = S1.
    return {B0: [], S1: [B0], Q: [B0], M1: [Q, S1]}


def fake(**kw):
    args = dict(parents=graph(), heads=[M1], tip=S1)
    args.update(kw)
    return Fake(**args)


FP = prdiff.fingerprint(FILES)


def carry(f, head=M1, tip=S1):
    return p.make_carry(f, OWNER, REPO, N, head, tip)


# ---------- fingerprint ----------
def test_fingerprint_format_rename_and_removed_lines_sorted_by_path():
    lines = prdiff.fingerprint_lines(list(reversed(FILES)))
    assert lines == ["modified - a.py s1", "renamed old.py b.py s2", "removed - c.py s3"]
    assert prdiff.fingerprint(FILES) == hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest()


def test_fingerprint_changes_with_blob_status_or_rename_source():
    base = prdiff.fingerprint(FILES)
    for i, change in ((0, {"sha": "zz"}), (1, {"previous_filename": "other.py"}), (2, {"status": "modified"})):
        files = [{**f, **change} if k == i else f for k, f in enumerate(FILES)]
        assert prdiff.fingerprint(files) != base


def test_entry_without_sha_is_refused():
    with pytest.raises(prdiff.Refuse):
        prdiff.fingerprint([{"filename": "a", "status": "added"}])


def test_3000_files_is_refused_and_2999_is_not():
    many = [{"filename": f"f{i:05d}", "status": "added", "sha": "x"} for i in range(3000)]
    with pytest.raises(prdiff.Refuse, match="truncated"):
        prdiff.list_files(fake(files=many), OWNER, REPO, N)
    assert len(prdiff.list_files(fake(files=many[:2999]), OWNER, REPO, N)) == 2999


# ---------- gate carry-over ----------
def test_carry_over_accepted():
    ok, why = carry(fake())(Q, FP)
    assert ok, why


def test_carry_over_through_two_merges():
    parents = {**graph(), S2: [S1], h(6): [M1, S2]}
    ok, why = carry(fake(parents=parents, heads=[h(6)], tip=S2), head=h(6), tip=S2)(Q, FP)
    assert ok, why


def test_changed_file_content_refused():
    changed = [{**FILES[0], "sha": "different"}, *FILES[1:]]
    ok, why = carry(fake(files=changed))(Q, FP)
    assert not ok and "QA-Diff does not match" in why


def test_main_touched_a_pr_file_refused():
    # the merge from main rewrote a.py: its blob at the head differs from the one QA saw
    ok, _ = carry(fake(files=[{**FILES[0], "sha": "from-main"}, *FILES[1:]]))(Q, FP)
    assert not ok


def test_authored_commit_on_pr_side_refused():
    authored = h(7)
    parents = {**graph(), authored: [Q], M1: [authored, S1]}
    ok, why = carry(fake(parents=parents))(Q, FP)
    assert not ok and "not a merge" in why


def test_merge_bringing_in_commit_not_on_base_refused():
    stray = h(8)  # a commit that is not an ancestor of the base tip
    parents = {**graph(), stray: [B0], M1: [Q, stray]}
    ok, why = carry(fake(parents=parents))(Q, FP)
    assert not ok and "not on the base" in why


def test_tampered_fingerprint_refused():
    ok, _ = carry(fake())(Q, "0" * 64)
    assert not ok


def test_head_moved_between_reads_refused():
    ok, why = carry(fake(heads=[h(9)]))(Q, FP)
    assert not ok and "head moved" in why


def test_chain_longer_than_250_refused():
    parents = dict(graph())
    prev = Q
    for i in range(300):
        cur = h(1000 + i)
        parents[cur] = [prev, S1]
        prev = cur
    ok, why = carry(fake(parents=parents, heads=[prev]), head=prev)(Q, FP)
    assert not ok and "250" in why
    # exactly within the limit still works
    parents2, prev = dict(graph()), Q
    for i in range(prdiff.MAX_CHAIN - 1):
        cur = h(1000 + i)
        parents2[cur] = [prev, S1]
        prev = cur
    assert carry(fake(parents=parents2, heads=[prev]), head=prev)(Q, FP)[0]


def test_qa_commit_not_on_first_parent_chain_refused():
    ok, _ = carry(fake())(h(77), FP)
    assert not ok


# ---------- check_qa wiring ----------
def verdict_pr(diff=FP, commit=Q):
    body = f"QA-Verdict: APPROVED\nQA-Commit: {commit}\n" + (f"QA-Diff: {diff}\n" if diff else "")
    return {
        "headRefOid": M1,
        "labels": [{"name": "qa:approved"}],
        "comments": [{"authorAssociation": "COLLABORATOR", "body": body}],
    }


def test_check_qa_carries_over_and_reports_it():
    r = p.check_qa(verdict_pr(), carry(fake()))
    assert r.ok and "carried over" in r.detail


def test_verdict_without_qa_diff_never_carries_over():
    r = p.check_qa(verdict_pr(diff=None), carry(fake()))
    assert not r.ok and "no QA-Diff" in r.detail


def test_without_carry_callable_behaviour_is_unchanged():
    r = p.check_qa(verdict_pr(), None)
    assert not r.ok and "stale" in r.detail


def test_carry_refusal_keeps_the_stale_failure():
    r = p.check_qa(verdict_pr(diff="0" * 64), carry(fake()))
    assert not r.ok and "stale" in r.detail and "carry-over refused" in r.detail


def test_carry_over_still_needs_the_label():
    pr = verdict_pr() | {"labels": []}
    assert not p.check_qa(pr, carry(fake())).ok


# ---------- qa_diff helper ----------
def test_qa_diff_prints_for_matching_head():
    assert qa_diff.compute(fake(heads=[Q]), OWNER, REPO, N, Q) == FP


def test_qa_diff_refuses_when_head_differs_from_reviewed_commit():
    with pytest.raises(qa_diff.prdiff.Refuse, match="reviewed"):
        qa_diff.compute(fake(heads=[M1]), OWNER, REPO, N, Q)


def test_qa_diff_refuses_when_head_moves_while_reading():
    with pytest.raises(qa_diff.prdiff.Refuse, match="head moved"):
        qa_diff.compute(fake(heads=[Q, M1]), OWNER, REPO, N, Q)


@pytest.mark.parametrize("argv", [[], ["1"], ["x", Q], ["1; id", Q], ["1", "abc"], ["1", "A" * 40], ["-1", Q]])
def test_qa_diff_rejects_bad_input(argv, capsys):
    assert qa_diff.main(["qa_diff.py", *argv]) == 2
    assert "QA-Diff:" not in capsys.readouterr().out


# ---------- update_pr: only update-branch may be written ----------
class Recorder:
    def __init__(self, out="{}"):
        self.argvs, self.out = [], out

    def __call__(self, argv):
        self.argvs.append(argv)
        return self.out


UPD = f"repos/{OWNER}/{REPO}/pulls/{N}/update-branch"


@pytest.mark.parametrize(
    "method,path,fields",
    [
        ("PUT", "repos/o/r/pulls/9/merge", {"expected_head_sha": M1}),
        ("PUT", "repos/o/r/git/refs/heads/main", {"expected_head_sha": M1}),
        ("PUT", "repos/o/r/pulls/9/update-branch/../merge", {"expected_head_sha": M1}),
        ("PUT", "repos/o/r/pulls/9/update-branch", {}),
        ("PUT", "repos/o/r/pulls/9/update-branch", {"expected_head_sha": M1, "merge_method": "squash"}),
        ("PUT", "repos/o/r/pulls/9/update-branch", {"expected_head_sha": "main"}),
        ("PUT", "repos/o/r/pulls/x/update-branch", {"expected_head_sha": M1}),
        ("POST", UPD, {"expected_head_sha": M1}),
        ("PATCH", "repos/o/r/pulls/9", {"state": "closed"}),
        ("DELETE", "repos/o/r/git/refs/heads/x", {}),
        ("put", UPD, {"expected_head_sha": M1}),
        ("GET", UPD, {}),
        ("GET", "repos/o/r/pulls/9/merge", {}),
        ("GET", "graphql", {}),
        ("GET", "repos/o/r/contents/secrets", {}),
        ("GET", "repos/o/r/pulls/9", {"x": "1"}),
    ],
)
def test_update_pr_rejects_other_endpoints_methods_and_fields(method, path, fields):
    run = Recorder()
    with pytest.raises(update_pr.Rejected):
        update_pr.request(method, path, fields, run=run)
    assert run.argvs == []


def test_update_pr_single_allowed_write_uses_expected_head_sha():
    run = Recorder('{"message": "Updating pull request branch."}')
    update_pr.request("PUT", UPD, {"expected_head_sha": M1}, run=run)
    assert run.argvs == [["gh", "api", "-X", "PUT", UPD, "-f", f"expected_head_sha={M1}"]]


def test_update_flow_reads_then_puts_once_when_behind():
    f = fake(heads=[Q], tip=S1)

    def run(argv):
        if "PUT" in argv:
            writes.append(argv)
            return "{}"
        return json.dumps(f(argv[2]))

    writes: list = []
    msg = update_pr.update(N, OWNER, REPO, run=run)
    assert len(writes) == 1 and writes[0][4] == UPD and "behind" in msg


def test_update_flow_does_nothing_when_up_to_date():
    f = fake(heads=[M1], tip=S1)
    writes = []

    def run(argv):
        writes.append(argv) if "PUT" in argv else None
        return json.dumps(f(argv[2]))

    assert "up to date" in update_pr.update(N, OWNER, REPO, run=run)
    assert writes == []


@pytest.mark.parametrize("argv", [[], ["x"], ["1; id"], ["$(id)"], ["1", "2"], ["-1"], ["²"]])
def test_update_pr_rejects_non_digit_input(argv, capsys):
    assert update_pr.main(["update_pr.py", *argv]) == 2


# ---------- update_pr: the head branch must be a same-repo conventional feature branch (QA F1) ----------
def run_update(f):
    writes: list = []

    def run(argv):
        if "PUT" in argv:
            writes.append(argv)
            return "{}"
        return json.dumps(f(argv[2]))

    return writes, run


@pytest.mark.parametrize(
    "attrs",
    [
        {"head_ref": "main"},
        {"head_ref": "trunk", "default_branch": "trunk"},
        {"head_ref": "feature/x", "default_branch": "feature/x"},
        {"head_repo": "someone/r"},
        {"head_repo": None},
        {"head_ref": "Feature/Bad_Name"},
        {"head_ref": "release/../main"},
        {"head_ref": "wip"},
    ],
)
def test_update_refuses_unsafe_head_branches_and_sends_no_put(attrs):
    f = fake(heads=[Q])
    for k, v in attrs.items():
        setattr(f, k, v)
    writes, run = run_update(f)
    with pytest.raises(update_pr.prdiff.Refuse):
        update_pr.update(N, OWNER, REPO, run=run)
    assert writes == []


def test_update_normal_feature_branch_sends_exactly_one_put():
    writes, run = run_update(fake(heads=[Q]))
    update_pr.update(N, OWNER, REPO, run=run)
    assert len(writes) == 1


@pytest.mark.parametrize("bad", ["a b.py", "a\rb.py", "a\nb.py", "a\tb.py", "a\x00b", "a\x7fb"])
def test_names_with_space_or_control_characters_are_refused(bad):
    for key in ("filename", "previous_filename"):
        entry = {"filename": "ok.py", "status": "renamed", "sha": "s", "previous_filename": "old.py"}
        entry[key] = bad
        with pytest.raises(prdiff.Refuse):
            prdiff.fingerprint_lines([entry])


def test_unusual_base_branch_name_does_not_crash_pin_and_blocks_carry_over():
    f = fake(heads=[M1])
    f.base_ref = "weird branch"
    head, tip, _ = prdiff.pin(f, OWNER, REPO, N)
    assert head == M1 and tip is None
    assert not any("branches/" in c for c in f.calls)
    ok, why = p.make_carry(f, OWNER, REPO, N, head, tip)(Q, FP)
    assert not ok and "base branch" in why


def test_update_main_exits_cleanly_on_json_and_value_errors(monkeypatch, capsys):
    def boom(*a, **k):
        raise json.JSONDecodeError("bad", "x", 0)

    monkeypatch.setattr(update_pr.prdiff, "repo_slug", lambda: (OWNER, REPO))
    monkeypatch.setattr(update_pr, "update", boom)
    assert update_pr.main(["update_pr.py", "9"]) == 1
    assert "error:" in capsys.readouterr().err
    monkeypatch.setattr(update_pr, "update", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    assert update_pr.main(["update_pr.py", "9"]) == 1


@pytest.mark.parametrize(
    "path",
    [
        "repos/o/r/branches/main/protection",
        "repos/o/r/branches/feature/x/protection",
        "repos/o/r/branches/main/protection/required_status_checks",
        "repos/o/r/branches/main/protection/",
        "repos/o/.",
        "repos/o/..",
        "repos/./r",
        "repos/o/./pulls/9",
    ],
)
def test_allowlist_refuses_protection_and_dot_segments(path):
    assert not prdiff.is_read_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "repos/o/.github",
        "repos/o/r/branches/feature/x",
        "repos/o/r/branches/release/v1.2.0",
        "repos/o/r/branches/chore/branch-protection",
        "repos/o/r/branches/chore/protection-docs",
    ],
)
def test_allowlist_reads_dotted_repos_and_slashed_branches(path):
    assert prdiff.is_read_path(path)
