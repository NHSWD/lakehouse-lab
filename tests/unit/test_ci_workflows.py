"""Guards on when CI runs."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"


def test_only_conventions_reruns_on_title_and_label_edits():
    edits = re.compile(r"types: \[.*(edited|labeled)")
    assert [p.name for p in sorted(WORKFLOWS.glob("*.yml")) if edits.search(p.read_text())] == ["conventions.yml"]


def test_the_workflows_of_the_removed_compose_stack_are_gone():
    assert not (WORKFLOWS / "stack-core.yml").exists() and not (WORKFLOWS / "e2e-slice.yml").exists()


def test_every_workflow_is_valid_yaml():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        assert "jobs" in yaml.safe_load(path.read_text()), path.name
