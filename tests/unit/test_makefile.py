import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not shutil.which("make") or not shutil.which("git"), reason="needs make and git")


def make(*args, cwd=ROOT):
    return subprocess.run(["make", "-f", str(ROOT / "Makefile"), *args], cwd=cwd, capture_output=True, text=True)


@pytest.mark.parametrize("pr", ["1; echo INJECTED", "$(echo INJECTED)", "1 2", "abc", "", "-1"])
def test_pr_ready_rejects_non_digit_pr(pr):
    r = make("pr-ready", f"PR={pr}")
    assert r.returncode == 2
    assert "INJECTED" not in r.stdout.replace("make pr-ready PR=<n>", "")


@pytest.mark.parametrize("base", ["x; echo INJECTED", "$(echo INJECTED)", "-x", "a b", "a`id`"])
def test_conventions_rejects_unsafe_base(base):
    r = make("conventions", f"BASE={base}")
    assert r.returncode == 2
    assert "invalid BASE" in r.stdout


def test_pr_ready_dry_run_does_not_expand_input():
    r = make("-n", "pr-ready", "PR=1; echo INJECTED")
    assert 'python3 scripts/pr_ready.py "$PR"' in r.stdout
    assert "INJECTED" not in r.stdout


def test_stack_lock_is_shared_across_worktrees(tmp_path):
    def git(*a, cwd):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True
        )

    main, other = tmp_path / "main", tmp_path / "other"
    main.mkdir()
    git("init", "-q", "-b", "main", cwd=main)
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=main)
    git("worktree", "add", "-q", "-b", "feature/other", str(other), cwd=main)

    assert make("stack-lock", cwd=main).returncode == 0
    second = make("stack-lock", cwd=other)
    assert second.returncode != 0 and "held by" in second.stdout
    assert make("stack-unlock", cwd=main).returncode == 0
    assert make("stack-lock", cwd=other).returncode == 0
    assert make("stack-unlock", cwd=other).returncode == 0
    assert not (main / ".git" / "stack-lock").exists()
