import json
from pathlib import Path

PERMS = json.loads((Path(__file__).resolve().parents[2] / ".claude" / "settings.json").read_text())["permissions"]


def test_no_wildcard_allows_that_bypass_denies():
    allow = PERMS["allow"]
    assert not [a for a in allow if a.startswith("Bash(git push")], "pushes must prompt"
    for bad in ("Bash(make:*)", "Bash(make *)", "Bash(uv:*)", "Bash(uv run:*)", "Bash(uv *)"):
        assert bad not in allow
    assert "Bash(make check)" in allow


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


def test_every_make_allow_is_exact():
    makes = [a for a in PERMS["allow"] if a.startswith("Bash(make")]
    assert makes
    assert not [a for a in makes if "*" in a or ":" in a], makes
    assert "Bash(make pr-ready PR=*)" not in PERMS["allow"] and "Bash(make doctor)" not in PERMS["allow"]


def test_python_script_allows_are_not_a_broad_glob():
    assert "Bash(python3 scripts/*)" not in PERMS["allow"]
    assert {"Bash(python3 scripts/pr_ready.py *)", "Bash(python3 scripts/conventions.py *)"} <= set(PERMS["allow"])


def test_git_fetch_exec_denies():
    assert {"Bash(git fetch*upload-pack*)", "Bash(git fetch*--exec*)"} <= set(PERMS["deny"])


def test_every_git_fetch_allow_is_exact():
    fetches = [a for a in PERMS["allow"] if a.startswith("Bash(git fetch")]
    assert fetches
    assert not [a for a in fetches if "*" in a or ":" in a], fetches
    assert "Bash(git fetch*--u*)" in PERMS["deny"]


def test_abbreviated_upload_pack_matches_no_allow_rule():
    import fnmatch

    cmd = "git fetch --upl=touch-marker ."
    for rule in PERMS["allow"]:
        pattern = rule.removeprefix("Bash(").removesuffix(")")
        assert not fnmatch.fnmatchcase(cmd, pattern.replace(":*", " *")), rule
    assert any(fnmatch.fnmatchcase(cmd, r[5:-1]) for r in PERMS["deny"] if r.startswith("Bash(git fetch*--u"))


def test_adr_0004_allow_rules_are_exact_script_rules_and_no_deny_was_removed():
    import subprocess

    assert {"Bash(python3 scripts/update_pr.py *)", "Bash(python3 scripts/qa_diff.py *)"} <= set(PERMS["allow"])
    scripts = [a for a in PERMS["allow"] if a.startswith("Bash(python3 scripts/")]
    names = ("pr_ready", "conventions", "update_pr", "qa_diff", "merge_main", "pr_conflicts")
    assert sorted(scripts) == sorted(f"Bash(python3 scripts/{s}.py *)" for s in names)
    for d in ("Bash(gh api*-X*)", "Bash(gh api*--method*)", "Bash(gh api*merge*)", "Bash(gh api * -X PUT *merge*)"):
        assert d in PERMS["deny"]
    assert not [a for a in PERMS["allow"] if "update-branch" in a or a.startswith("Bash(gh api")]
    root = Path(__file__).resolve().parents[2]
    old = subprocess.run(["git", "show", "origin/main:.claude/settings.json"], cwd=root, capture_output=True, text=True)
    if old.returncode == 0:
        assert set(json.loads(old.stdout)["permissions"]["deny"]) <= set(PERMS["deny"])


def test_merge_main_wrapper_is_the_only_merge_allow_and_git_merge_stays_denied():
    assert [a for a in PERMS["allow"] if "merge" in a] == ["Bash(python3 scripts/merge_main.py *)"]
    assert "Bash(git merge:*)" in PERMS["deny"]
    assert not [a for a in PERMS["allow"] if a.startswith(("Bash(git merge", "Bash(git push", "Bash(python3 -"))]
