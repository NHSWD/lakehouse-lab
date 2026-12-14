"""deploy/compose/polaris/bootstrap.sh run against a stub admin tool. No Docker needed."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "compose" / "polaris" / "bootstrap.sh"
SHELLS = [s for s in ("sh", "bash", "dash") if shutil.which(s)]


def run_bootstrap(tmp_path, shell, secret, exit_code=0):
    # stub admin tool: echoes its command line, which holds the secret, then the secret twice with no final newline
    stub = tmp_path / "java"
    stub.write_text(f'#!/bin/sh\nprintf \'args: %s\\n\' "$*"\nprintf \'%s and %s\' "$S" "$S" >&2\nexit {exit_code}\n')
    stub.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "JAVA_OPTS_APPEND": "-Xmx1m -Dx=y",
        "POLARIS_REALM": "R",
        "POLARIS_ROOT_CLIENT_ID": "id",
        "POLARIS_ROOT_CLIENT_SECRET": secret,
        "S": secret,
    }
    return subprocess.run([shell, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("secret", ["0a1b2c3d", "a/b&c", r"a.*[z]^$\1\n", "*", "?[", "'q\" $(id) `id`"])
def test_secret_is_masked_literally(tmp_path, shell, secret):
    r = run_bootstrap(tmp_path, shell, secret)
    assert r.returncode == 0, r.stderr
    tool = "-Xmx1m -Dx=y -jar /deployments/polaris-admin-tool.jar"
    assert r.stdout == f"args: {tool} bootstrap -r R -c R,id,***\n*** and ***\n"
    assert r.stderr == ""


def test_exit_code_of_the_tool_is_preserved(tmp_path):
    assert run_bootstrap(tmp_path, "sh", "a/b&c", exit_code=3).returncode == 3
