"""Guards on when CI runs: a filter that misses a `core` input would skip the boot without anyone noticing."""

import posixpath
import re
from fnmatch import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
FILTERS = re.findall(r"^ {14}- '([^']+)'$", (WORKFLOWS / "stack-core.yml").read_text(), re.MULTILINE)


def covered(path: str) -> bool:
    return any(fnmatch(path, pattern) for pattern in FILTERS)


def test_every_file_a_core_service_mounts_triggers_the_boot():
    compose = (ROOT / "deploy/compose/docker-compose.yml").read_text()
    services = re.split(r"^  (?=[a-z][a-z-]*:$)", compose, flags=re.MULTILINE)
    core = [s for s in services if "profiles: [core]" in s]
    sources = [m for s in core for m in re.findall(r"^\s+- (\.\.?/[^:]+):", s, re.MULTILINE)]
    assert sources
    paths = [posixpath.normpath(f"deploy/compose/{m}") for m in sources]
    assert [p for p in paths if not covered(p)] == []


def test_every_filter_entry_exists():
    assert FILTERS
    assert [p for p in FILTERS if not (ROOT / p.removesuffix("/**")).exists()] == []


def test_only_conventions_reruns_on_title_and_label_edits():
    edits = re.compile(r"types: \[.*(edited|labeled)")
    assert [p.name for p in sorted(WORKFLOWS.glob("*.yml")) if edits.search(p.read_text())] == ["conventions.yml"]
