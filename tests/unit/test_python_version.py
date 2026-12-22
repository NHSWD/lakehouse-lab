"""The Python version is declared once, in .python-version; every other place that names one has to follow it.

The Superset image is the exception: upstream publishes no tag above 3.12.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[2]
VERSION = (ROOT / ".python-version").read_text().strip()
SUPERSET_VERSION = "3.12"
IMAGES = ROOT / "deploy" / "images"
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_declared_as_major_minor():
    assert re.fullmatch(r"3\.\d+", VERSION)


def test_requires_python_follows_and_ruff_derives_from_it():
    assert PYPROJECT["project"]["requires-python"] == f">={VERSION}"
    assert "target-version" not in PYPROJECT["tool"]["ruff"]


def test_python_images_follow_and_are_pinned_by_digest():
    files = [*IMAGES.glob("*/Dockerfile"), *(ROOT / "deploy" / "k8s").rglob("*.yaml")]
    refs = [r for f in files for r in re.findall(r"(?:FROM|image:) +(python:\S+)", f.read_text())]
    assert refs
    for ref in refs:
        assert re.fullmatch(rf"python:{re.escape(VERSION)}-[a-z]+@sha256:[0-9a-f]{{64}}", ref), ref


def test_image_locks_are_compiled_for_the_image_python():
    for lock in IMAGES.glob("*/requirements.txt"):
        expected = SUPERSET_VERSION if lock.parent.name == "superset" else VERSION
        assert f"--python-version {expected} " in lock.read_text(), lock


def test_code_run_by_the_superset_image_keeps_its_target():
    assert f":6.1.0-py{SUPERSET_VERSION.replace('.', '')}@" in (IMAGES / "superset" / "Dockerfile").read_text()
    targets = PYPROJECT["tool"]["ruff"]["per-file-target-version"]
    assert set(targets.values()) == {f"py{SUPERSET_VERSION.replace('.', '')}"}
    assert all((ROOT / path).is_file() for path in targets)


def test_workflows_that_use_the_runner_python_read_the_version_file():
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        for job in re.split(r"(?m)^(?=  [\w-]+:\s*(?:#.*)?$)", workflow.read_text()):
            if re.search(r"(?m)^[^#\n]*(python3 |make (deps|up)\b)", job):
                assert "python-version-file: .python-version" in job, workflow.name
