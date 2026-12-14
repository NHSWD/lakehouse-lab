import pytest

from scripts import conventions as c


@pytest.mark.parametrize(
    "subject",
    ["feat: add doctor", "fix(ci): pin uv", "feat(api)!: drop v1", "docs(adr): add 0001", "revert: undo x"],
)
def test_good_subjects(subject):
    assert c.check_title(subject) == []


@pytest.mark.parametrize(
    "subject",
    ["Add doctor", "feat add doctor", "feat:no space", "Feat: caps", "feature: wrong type", "feat(): empty", "feat: "],
)
def test_bad_subjects(subject):
    assert c.check_title(subject)


@pytest.mark.parametrize(
    "name",
    ["main", "feature/make-doctor", "bugfix/fix-port-check", "chore/m0-bootstrap", "release/v1.2.0", "hotfix/a"],
)
def test_good_branches(name):
    assert c.check_branch(name) == []


@pytest.mark.parametrize(
    "name",
    [
        "agent/platform-engineer/12",
        "feature/Make-Doctor",
        "feature/-x",
        "feature/x-",
        "feature/a--b",
        "feature/a_b",
        "feat/x",
        "develop",
        "feature/",
        "main\n",
        "feature/x\n",
    ],
)
def test_bad_branches(name):
    assert c.check_branch(name)


def test_agent_trailer_required_and_validated():
    ok = "feat: x\n\nbody\n\nAgent: platform-engineer\nCo-Authored-By: Someone <a@b.c>"
    assert c.check_commit(ok, require_agent=True) == []
    assert c.check_commit("feat: x", require_agent=True) == ["missing 'Agent: <role>' trailer"]
    assert c.check_commit("feat: x", require_agent=False) == []
    assert any("unknown agent role" in p for p in c.check_commit("feat: x\n\nAgent: wizard", require_agent=True))
    assert any("blank line" in p for p in c.check_commit("feat: x\nbody"))


def test_commits_range_starting_with_dash_is_rejected(capsys):
    from scripts import conventions

    for rng in ("--output=/tmp/x", "-1"):
        assert conventions.main(["conventions.py", "commits", rng, "--require-agent"]) == 2
    assert "must not start with" in capsys.readouterr().out
