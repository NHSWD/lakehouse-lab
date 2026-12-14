"""Guards on .github/workflows/update-prs.yml: it holds a write token, so its reach must not grow silently."""

import re
from pathlib import Path

WORKFLOW = (Path(__file__).resolve().parents[2] / ".github/workflows/update-prs.yml").read_text()


def test_runs_only_on_push_to_main():
    triggers = WORKFLOW.split("\non:\n")[1].split("\npermissions:")[0]
    assert triggers.strip() == "push:\n    branches: [main]"


def test_key_comes_from_the_restricted_environment_and_job_is_skipped_when_unconfigured():
    assert "environment: pr-updater" in WORKFLOW
    assert "if: vars.PR_UPDATER_APP_ID != ''" in WORKFLOW


def test_token_is_limited_to_contents_and_pull_requests():
    assert re.findall(r"permission-([a-z-]+): (\w+)", WORKFLOW) == [("contents", "write"), ("pull-requests", "write")]
    assert "persist-credentials: false" in WORKFLOW


def test_updates_only_approved_prs_through_the_guarded_script():
    assert re.findall(r"\$\(list ([a-z:-]+)\)", WORKFLOW) == ["qa:approved", "ready-for-merge"]
    assert 'python3 scripts/update_pr.py "$n"' in WORKFLOW
    assert "gh api" not in WORKFLOW


def test_actions_are_pinned_to_a_commit():
    refs = re.findall(r"uses: \S+@(\S+)", WORKFLOW)
    assert refs and all(re.fullmatch(r"[0-9a-f]{40}", ref) for ref in refs)
