"""The Superset image installs its extra packages from a hashed lock file (#330)."""

import re
from pathlib import Path

SUPERSET = Path(__file__).resolve().parents[2] / "deploy" / "images" / "superset"


def pins(name):
    return set(re.findall(r"^([a-z0-9-]+==[^\s;]+)", (SUPERSET / name).read_text(), re.M))


def test_the_lock_holds_every_direct_pin_with_hashes():
    lock = (SUPERSET / "requirements.txt").read_text()
    assert pins("requirements.in") and pins("requirements.in") <= pins("requirements.txt")
    entries = re.split(r"^(?=[a-z])", lock, flags=re.M)[1:]
    assert all("--hash=sha256:" in entry for entry in entries)


def test_the_dockerfile_installs_only_from_the_lock():
    dockerfile = (SUPERSET / "Dockerfile").read_text()
    installs = [line for line in dockerfile.splitlines() if "pip install" in line]
    assert len(installs) == 1
    assert "--require-hashes -r /tmp/requirements.txt" in installs[0]
