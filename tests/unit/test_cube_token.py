"""Cube keeps its Trino driver, so the svc-cube token must be renewed on a driver that already exists (#248)."""

import shutil
import subprocess
from pathlib import Path

import pytest

CUBE_JS = Path(__file__).resolve().parents[2] / "deploy/compose/cube/cube.js"

CHECK_JS = Path(__file__).with_name("cube_token_check.js")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_cached_driver_gets_a_renewed_token():
    res = subprocess.run(["node", str(CHECK_JS), str(CUBE_JS)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
