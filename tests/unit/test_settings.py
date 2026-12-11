import json
from pathlib import Path

PERMS = json.loads((Path(__file__).resolve().parents[2] / ".claude" / "settings.json").read_text())["permissions"]


def test_no_wildcard_allows_that_bypass_denies():
    allow = PERMS["allow"]
    assert not [a for a in allow if a.startswith("Bash(git push")], "pushes must prompt"
    for bad in ("Bash(make:*)", "Bash(make *)", "Bash(uv:*)", "Bash(uv run:*)", "Bash(uv *)"):
        assert bad not in allow
    assert "Bash(make pr-ready PR=*)" in allow


def test_merge_approve_and_ref_denies_present():
    required = {
        "Bash(gh pr merge*)",
        "Bash(gh pr review*--approve*)",
        "Bash(gh pr review* -a*)",
        "Bash(gh api*merge*)",
        "Bash(gh api*Merge*)",
        "Bash(gh api*git/refs*)",
        "Bash(gh api*-X*)",
        "Bash(gh api*--method*)",
        "Bash(git push*:main*)",
        "Bash(git push*:refs/heads/main*)",
        "Bash(git push* --force*)",
        "Bash(git push* +*)",
    }
    assert required <= set(PERMS["deny"])


def test_original_denies_kept():
    for d in ("Bash(gh pr merge:*)", "Bash(git push --force*)", "Bash(git merge:*)", "Bash(gh pr ready:*)"):
        assert d in PERMS["deny"]
