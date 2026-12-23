"""The smoke test keeps the Trino token and the client secret out of process arguments."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from scripts.kube.smoke.base import SmokeBase

TOKEN, SECRET = "TOKEN-SENTINEL", "SECRET-SENTINEL"

# Stands in for the Trino CLI: records its arguments and the config file it was pointed at.
TRINO_STUB = """#!/bin/sh
printf '%s\\n' "$@" >"$OUT/argv"
cat "$TRINO_CONFIG" >"$OUT/config"
ls -l "$TRINO_CONFIG" >"$OUT/mode"
echo '"1"'
"""


class Cluster:
    """Runs the pod shell locally, with tmp_path as the pod's /dev/shm; answers the token request itself."""

    def __init__(self, tmp_path: Path):
        self.tmp, self.argv, self.python = tmp_path, [], []

    def kubectl(self, *args: str, stdin: str | None = None, timeout: int = 900) -> str:
        self.argv.extend(args)
        cmd = list(args[args.index("--") + 1 :])
        if cmd[0] == "python":
            self.python.append(stdin)
            return TOKEN + "\n"
        cmd[2] = cmd[2].replace("/dev/shm", str(self.tmp / "shm"))
        env = {
            "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "OUT": str(self.tmp),
            "TRINO_HTTPS_PORT": "8443",
        }
        return subprocess.run(cmd, input=stdin, env=env, capture_output=True, text=True, check=True).stdout


def test_trino_token_and_client_secret_stay_out_of_process_arguments(tmp_path):
    (tmp_path / "shm").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "trino").write_text(TRINO_STUB)
    (tmp_path / "bin" / "trino").chmod(0o755)
    smoke = SmokeBase.__new__(SmokeBase)
    smoke.c, smoke.env = Cluster(tmp_path), {"KEYCLOAK_SVC_E2E_SECRET": SECRET, "KEYCLOAK_REALM": "lakehouse"}

    assert smoke.trino("SELECT 'a b'") == '"1"'

    in_pod = (tmp_path / "argv").read_text()
    assert "SELECT 'a b'" in in_pod
    for argv in (" ".join(smoke.c.argv), in_pod):
        assert TOKEN not in argv and SECRET not in argv
    assert SECRET in smoke.c.python[0], "the client secret reaches the pod on stdin"
    assert (tmp_path / "config").read_text() == f"access-token={TOKEN}\n"
    assert (tmp_path / "mode").read_text().startswith("-rw-------")
    assert not list((tmp_path / "shm").iterdir()), "the token file is removed"
