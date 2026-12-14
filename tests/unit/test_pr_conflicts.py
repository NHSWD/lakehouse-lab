"""scripts/pr_conflicts.py against a fake GitHub (no network, no writes)."""

import re

import pytest

from scripts import pr_conflicts as pc
from scripts import prdiff

OWNER, REPO = "o", "r"
TIP = "a" * 40


class Fake:
    """prs: number -> dict(ref, repo, behind, mergeable: list of successive values, state)."""

    def __init__(self, prs):
        self.prs, self.calls, self.reads = prs, [], {}

    def __call__(self, path):
        assert prdiff.is_read_path(path), path
        self.calls.append(path)
        if path == "repos/o/r/pulls?state=open&per_page=100":
            return [{"number": n} for n in self.prs]
        if m := re.fullmatch(r"repos/o/r/pulls/(\d+)", path):
            n = int(m[1])
            pr = self.prs[n]
            i = self.reads.get(n, 0)
            self.reads[n] = i + 1
            seq = pr.get("mergeable", [True])
            return {
                "mergeable": seq[min(i, len(seq) - 1)],
                "mergeable_state": pr.get("state", "clean"),
                "head": {"sha": f"{n:040x}", "ref": pr["ref"], "repo": {"full_name": pr.get("repo", "o/r")}},
                "base": {"ref": "main"},
            }
        if path == "repos/o/r/branches/main":
            return {"commit": {"sha": TIP}}
        if m := re.fullmatch(rf"repos/o/r/compare/{TIP}\.\.\.([0-9a-f]{{40}})", path):
            return {"behind_by": self.prs[int(m[1], 16)]["behind"]}
        raise AssertionError(path)


def run(prs, sleeps=None):
    fake = Fake(prs)
    sl = [] if sleeps is None else sleeps
    return pc.scan(fake, OWNER, REPO, sleep=sl.append), fake


def test_clean():
    lines, _ = run({1: dict(ref="feature/a", behind=0)})
    assert lines == ["#1 feature/a behind_by=0 clean"]


def test_behind_but_clean_mergeable():
    lines, _ = run({2: dict(ref="feature/b", behind=3)})
    assert lines == ["#2 feature/b behind_by=3 behind"]


def test_behind_count_is_per_pr():
    lines, _ = run({1: dict(ref="feature/a", behind=0), 2: dict(ref="feature/b", behind=5)})
    assert lines == ["#1 feature/a behind_by=0 clean", "#2 feature/b behind_by=5 behind"]


def test_conflicting_false_and_dirty():
    assert run({3: dict(ref="feature/c", behind=1, mergeable=[False])})[0] == ["#3 feature/c behind_by=1 conflicting"]
    assert run({3: dict(ref="feature/c", behind=1, state="dirty")})[0] == ["#3 feature/c behind_by=1 conflicting"]


def test_unknown_then_resolved():
    sleeps = []
    lines, fake = run({4: dict(ref="feature/d", behind=0, mergeable=[None, None, True])}, sleeps)
    assert lines == ["#4 feature/d behind_by=0 clean"]
    assert fake.reads[4] == 3 and len(sleeps) == 2


def test_unknown_stays_unknown_after_bounded_polls():
    sleeps = []
    lines, fake = run({5: dict(ref="feature/e", behind=0, mergeable=[None])}, sleeps)
    assert lines == ["#5 feature/e behind_by=0 unknown"]
    assert fake.reads[5] == pc.POLLS and len(sleeps) == pc.POLLS - 1


def test_fork_head_is_flagged_and_not_compared():
    lines, fake = run({6: dict(ref="x", behind=0, repo="evil/r")})
    assert lines == ["#6 fork:evil/r:x behind_by=? unknown"]
    assert not any("compare" in c for c in fake.calls)


def test_only_get_allowlisted_paths_and_main_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(pc.prdiff, "repo_slug", lambda: (OWNER, REPO))
    fake = Fake({1: dict(ref="feature/a", behind=0), 2: dict(ref="feature/b", behind=0, mergeable=[False])})
    monkeypatch.setattr(pc.prdiff, "gh_get", fake)
    assert pc.main(["pr_conflicts.py"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "#1 feature/a behind_by=0 clean",
        "#2 feature/b behind_by=0 conflicting",
    ]
    monkeypatch.setattr(pc.prdiff, "gh_get", Fake({1: dict(ref="feature/a", behind=2)}))
    assert pc.main(["pr_conflicts.py"]) == 0


def test_100_open_prs_exits_nonzero_without_partial_output(monkeypatch, capsys):
    monkeypatch.setattr(pc.prdiff, "repo_slug", lambda: (OWNER, REPO))
    fake = Fake({n: dict(ref=f"feature/{n}", behind=0) for n in range(1, prdiff.PER_PAGE + 1)})
    monkeypatch.setattr(pc.prdiff, "gh_get", fake)
    assert pc.main(["pr_conflicts.py"]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "100 or more open PRs" in err
    assert len(fake.calls) == 1


def test_usage_goes_to_stderr(capsys):
    assert pc.main(["pr_conflicts.py", "x"]) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("usage:")


def test_missing_gh_is_a_clean_error(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert pc.main(["pr_conflicts.py"]) == 2
    out, err = capsys.readouterr()
    assert out == "" and err == "error: gh not found on PATH\n"


@pytest.mark.parametrize(
    "path",
    [
        "repos/o/r/pulls?state=closed&per_page=100",
        "repos/o/r/pulls?state=open&per_page=100&x=1",
        "repos/o/r/pulls?state=open",
    ],
)
def test_list_allowlist_is_exactly_one_shape(path):
    assert not prdiff.is_read_path(path)
    assert prdiff.is_read_path("repos/o/r/pulls?state=open&per_page=100")
