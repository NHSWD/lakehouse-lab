"""Smoke helpers (exec, Trino, waits) and the order the profile checks run in."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ..cluster import Cluster
from ..common import Refused, ns
from ..render import read_env


class SmokeBase:
    def __init__(self, c: Cluster, profiles: Sequence[str]):
        self.c, self.profiles = c, profiles
        self.env = read_env(Path(c.env_file()))

    def ok(self, msg: str) -> None:
        print(f"ok: {msg}")

    def fail(self, msg: str) -> None:
        raise Refused(f"FAIL: {msg}")

    def sh(self, profile: str, target: str, script: str, *, stdin: str | None = None, python: bool = False) -> str:
        cmd = ["python", "-"] if python else ["sh", "-c", script]
        args = ["-n", ns(profile), "exec", "-i", target, "--", *cmd]
        try:
            return self.c.kubectl(*args, stdin=script if python else stdin, timeout=600)
        except Refused as e:
            self.fail(str(e))
            return ""

    def svc_token(self) -> str:
        """Keycloak client-credentials token of svc-e2e, fetched from inside the cluster (Trino needs a login with governance)."""  # noqa: E501
        code = (
            "import json, os, urllib.parse as p, urllib.request as u\n"
            "b = p.urlencode({'grant_type': 'client_credentials', 'client_id': 'svc-e2e',"
            " 'client_secret': os.environ['KEYCLOAK_SVC_E2E_SECRET']}).encode()\n"
            f"r = u.urlopen('http://keycloak:8080/realms/{self.env['KEYCLOAK_REALM']}/protocol/openid-connect/token', b, timeout=20)\n"  # noqa: E501
            "print(json.load(r)['access_token'])\n"
        )  # noqa: E501
        return self.py("governance", "deploy/audit-writer", code).strip()

    def trino(self, sql: str) -> str:
        if "governance" not in self.profiles:
            return self.c.kubectl(
                "-n", ns("core"), "exec", "deploy/trino-coordinator", "--", "trino", "--execute", sql
            ).strip()
        script = (
            'trino --server "https://trino:${TRINO_HTTPS_PORT}" --truststore-path /etc/trino/tls/trino.pem'
            ' --access-token "$TRINO_TOKEN" --user service-account-svc-e2e --execute "$1"'
        )
        return self.c.kubectl(
            "-n", ns("core"), "exec", "deploy/trino-coordinator", "--",
            "env", f"TRINO_TOKEN={self.svc_token()}", "sh", "-c", script, "sh", sql,
        ).strip()  # fmt: skip

    def py(self, profile: str, target: str, code: str) -> str:
        return self.sh(profile, target, code, python=True)

    def ready(self, profile: str, *statefulsets: str) -> None:
        self.c.kubectl("-n", ns(profile), "wait", "--for=condition=available", "deployment", "--all", "--timeout=600s")
        for sts in statefulsets:
            self.c.kubectl(
                "-n",
                ns(profile),
                "wait",
                "--for=jsonpath={.status.readyReplicas}=1",
                f"statefulset/{sts}",
                "--timeout=600s",  # noqa: E501
            )

    def run_all(self) -> None:
        self.c.guard()
        self.core()
        if "etl" in self.profiles:
            self.etl()
        for name in ("governance", "bi", "ai", "obs"):
            if name in self.profiles:
                getattr(self, name)()
        print("k8s smoke passed: " + ", ".join(self.profiles))
