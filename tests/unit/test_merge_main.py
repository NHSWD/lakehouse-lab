"""scripts/merge_main.py against real temporary git repos (a bare origin plus a working clone)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import merge_main as mm

ROOT = Path(__file__).resolve().parents[2]


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def commit(cwd, name, text, msg="chore: change"):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """work: a clone of bare origin, on feature/x, with a pre-push hook that records any push."""
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(work))
    for k, v in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        git(work, "config", k, v)
    git(work, "checkout", "-q", "-b", "main")
    commit(work, "a.txt", "base\n")
    git(work, "push", "-q", "origin", "main")
    git(work, "remote", "set-head", "origin", "main")
    git(work, "checkout", "-q", "-b", "feature/x")
    hook = work / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\ntouch {tmp_path}/pushed\n")
    hook.chmod(0o755)
    monkeypatch.chdir(work)
    for k in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(k)
    return work


def advance_main(tmp_path, name, text):
    """Another clone pushes a commit to origin/main."""
    other = tmp_path / "other"
    if not other.exists():
        git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(other))
        for k, v in (("user.name", "o"), ("user.email", "o@example.com"), ("commit.gpgsign", "false")):
            git(other, "config", k, v)
    commit(other, name, text, "feat: upstream")
    git(other, "push", "-q", "origin", "main")


def test_clean_merge(repo, tmp_path, capsys):
    advance_main(tmp_path, "up.txt", "up\n")
    commit(repo, "mine.txt", "mine\n")
    assert mm.main(["merge_main.py", "merge"]) == 0
    assert (repo / "up.txt").exists() and (repo / "mine.txt").exists()
    assert len(git(repo, "log", "-1", "--format=%P").split()) == 2  # a merge commit
    assert not (tmp_path / "pushed").exists()


def test_conflict_leaves_merge_in_progress_then_abort(repo, tmp_path, capsys):
    advance_main(tmp_path, "a.txt", "upstream\n")
    commit(repo, "a.txt", "mine\n")
    before = git(repo, "rev-parse", "HEAD")
    assert mm.main(["merge_main.py", "merge"]) == 1
    out = capsys.readouterr().out
    assert "a.txt" in out and "CONFLICT" in out
    assert mm.merge_in_progress()
    assert mm.main(["merge_main.py", "merge"]) == 1  # refuses while a merge is in progress
    assert "already in progress" in capsys.readouterr().err
    assert mm.main(["merge_main.py", "abort"]) == 0
    assert not mm.merge_in_progress()
    assert git(repo, "rev-parse", "HEAD") == before
    assert (repo / "a.txt").read_text() == "mine\n"
    assert not (tmp_path / "pushed").exists()


def test_abort_without_merge_refused(repo, capsys):
    assert mm.main(["merge_main.py", "abort"]) == 1
    assert "nothing to abort" in capsys.readouterr().err


@pytest.mark.parametrize("cmd", ["merge", "abort"])
def test_refuses_on_main(repo, capsys, cmd):
    git(repo, "checkout", "-q", "main")
    assert mm.main(["merge_main.py", cmd]) == 1
    assert "default branch" in capsys.readouterr().err


@pytest.mark.parametrize("cmd", ["merge", "abort"])
def test_refuses_on_default_branch_that_is_not_main(repo, capsys, cmd):
    git(repo, "branch", "feature/dflt")
    git(repo, "update-ref", "refs/remotes/origin/feature/dflt", "HEAD")
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/feature/dflt")
    git(repo, "checkout", "-q", "feature/dflt")
    assert mm.main(["merge_main.py", cmd]) == 1
    assert "default branch" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["Feature/Y", "wip", "feature/a_b", "feature/UP"])
def test_refuses_non_conventional_branch(repo, capsys, name):
    git(repo, "checkout", "-q", "-b", name)
    assert mm.main(["merge_main.py", "merge"]) == 1
    assert "Conventional Branch" in capsys.readouterr().err


def test_refuses_detached_head(repo, capsys):
    git(repo, "checkout", "-q", "--detach")
    assert mm.main(["merge_main.py", "merge"]) == 1
    assert "detached" in capsys.readouterr().err


@pytest.mark.parametrize("dirty", ["tracked", "untracked"])
def test_refuses_dirty_worktree(repo, tmp_path, capsys, dirty):
    advance_main(tmp_path, "up.txt", "up\n")
    (repo / ("a.txt" if dirty == "tracked" else "new.txt")).write_text("dirty\n")
    assert mm.main(["merge_main.py", "merge"]) == 1
    assert "not clean" in capsys.readouterr().err
    assert not (repo / "up.txt").exists()  # nothing fetched-and-merged


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["x"],
        ["merge", "extra"],
        ["merge", "--abort"],
        ["abort", "origin"],
        ["MERGE"],
        ["push"],
        ["merge origin/main"],
    ],
)
def test_unexpected_argv_rejected(repo, argv, capsys):
    calls = []
    orig = mm.run_git
    mm.run_git = lambda a: calls.append(a) or orig(a)
    try:
        assert mm.main(["merge_main.py", *argv]) == 2
    finally:
        mm.run_git = orig
    assert calls == []


def test_run_git_gate_rejects_everything_else():
    for bad in (
        ("git", "push", "origin", "HEAD"),
        ("git", "merge", "origin/main"),
        ("git", "merge", "--no-edit", "origin/main"),
        ("git", "merge", "--no-edit", "origin/evil"),
        ("git", "fetch", "origin", "main"),
        ("git", "-c", "core.x=y", "fetch", "origin"),
        ("git", "reset", "--hard"),
        ("sh", "-c", "true"),
        ["git", "fetch", "origin"],  # a list, not the fixed tuple
    ):
        with pytest.raises(mm.Refuse):
            mm.run_git(bad)  # type: ignore[arg-type]


def test_only_fixed_git_commands_run_and_never_push(repo, tmp_path, monkeypatch):
    advance_main(tmp_path, "up.txt", "up\n")
    seen = []
    real = subprocess.run

    def spy(argv, **kw):
        seen.append((tuple(argv), kw.get("shell"), kw.get("env")))
        return real(argv, **kw)

    monkeypatch.setattr(mm.subprocess, "run", spy)
    assert mm.main(["merge_main.py", "merge"]) == 0
    argvs = [a for a, _, _ in seen]
    assert mm.FETCH in argvs and mm.MERGE in argvs
    assert all(a in mm.WRITE | mm.READ for a in argvs)
    assert not [a for a in argvs if "push" in a]
    assert all(shell is False for _, shell, _ in seen)
    assert not (tmp_path / "pushed").exists()
    assert git(tmp_path / "origin.git", "rev-parse", "main") == git(tmp_path / "other", "rev-parse", "HEAD")


def test_clean_env_strips_git_variables():
    env = mm.clean_env(
        {
            "PATH": "/bin",
            "HOME": "/h",
            "GIT_DIR": "/x",
            "GIT_WORK_TREE": "/y",
            "GIT_EXEC_PATH": "/z",
            "GIT_SSH_COMMAND": "touch pwned",
            "GIT_CONFIG_PARAMETERS": "'core.fsmonitor=evil'",
            "git_config_count": "1",
        }
    )
    assert not [
        k for k in env if k.upper().startswith("GIT_") and k not in ("GIT_TERMINAL_PROMPT", "GIT_MERGE_AUTOEDIT")
    ]
    assert env["PATH"] == "/bin" and env["HOME"] == "/h"


def test_hostile_git_env_does_not_redirect_git(repo, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    git(tmp_path, "init", "-q", str(elsewhere))
    advance_main(tmp_path, "up.txt", "up\n")
    marker = tmp_path / "pwned"
    monkeypatch.setenv("GIT_DIR", str(elsewhere / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(elsewhere))
    monkeypatch.setenv("GIT_SSH_COMMAND", f"touch {marker}")
    monkeypatch.setenv("GIT_EXEC_PATH", str(elsewhere))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(elsewhere))
    assert mm.main(["merge_main.py", "merge"]) == 0
    assert (repo / "up.txt").exists() and not marker.exists()
    assert not (elsewhere / "up.txt").exists()


def test_runs_as_a_script(repo, capsys):
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "merge_main.py"), "bogus"], capture_output=True, text=True
    )
    assert r.returncode == 2 and "usage" in r.stderr


def test_merge_argv_is_fully_qualified():
    assert mm.MERGE == ("git", "merge", "--no-edit", "refs/remotes/origin/main")


def test_local_branch_named_origin_main_is_never_merged(repo, tmp_path):
    git(repo, "checkout", "-q", "-b", "origin/main")  # shadows the short name `origin/main`
    commit(repo, "evil.txt", "evil\n")
    git(repo, "checkout", "-q", "feature/x")
    commit(repo, "mine.txt", "mine\n")
    advance_main(tmp_path, "up.txt", "up\n")
    assert mm.main(["merge_main.py", "merge"]) == 0
    assert (repo / "up.txt").exists() and not (repo / "evil.txt").exists()
    assert git(repo, "rev-parse", "HEAD^2") == git(repo, "rev-parse", "refs/remotes/origin/main")


def test_remote_tag_named_origin_main_is_never_merged(repo, tmp_path):
    commit(repo, "mine.txt", "mine\n")
    advance_main(tmp_path, "up.txt", "up\n")
    other = tmp_path / "other"
    git(other, "checkout", "-q", "-b", "evil")
    commit(other, "evil.txt", "evil\n")
    git(other, "tag", "origin/main")  # tag on an unreviewed commit; fetch auto-follows it
    git(other, "push", "-q", "origin", "evil", "origin/main")
    assert mm.main(["merge_main.py", "merge"]) == 0
    assert "origin/main" in git(repo, "tag", "-l").split()  # the tag really was fetched
    assert (repo / "up.txt").exists() and not (repo / "evil.txt").exists()
    assert git(repo, "rev-parse", "HEAD^2") == git(repo, "rev-parse", "refs/remotes/origin/main")
