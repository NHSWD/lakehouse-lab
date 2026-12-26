"""Smoke helpers (exec, Trino, waits) and the order the profile checks run in."""

from __future__ import annotations

import json
import ssl
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path

from ..cluster import Cluster
from ..common import Refused, ns
from ..forward import forwarding
from ..render import read_env

# what the checks run in pods: one file per script, so lint sees them
POD_SCRIPTS = Path(__file__).parent / "pod"


def script(name: str) -> str:
    return (POD_SCRIPTS / name).read_text()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class SmokeBase:
    def __init__(self, c: Cluster, profiles: Sequence[str]):
        self.c, self.profiles = c, profiles
        self.env = read_env(Path(self.c.env_file()))
        self.host_ports = {
            name: port
            for group in tomllib.loads((c.root / "deploy" / "ports.toml").read_text())["profiles"].values()
            for name, port in group.items()
        }

    def url(self, name: str, path: str = "", scheme: str = "http") -> str:
        """A forwarded host port of deploy/ports.toml."""
        return f"{scheme}://localhost:{self.host_ports[name]}{path}"

    def http(
        self,
        url: str,
        *,
        data: bytes | None = None,
        headers: dict | None = None,
        cafile: str | None = None,
        follow: bool = True,
    ) -> tuple[int, str, str]:
        """(status, Location header, body) of a request from the host; an HTTP error status is a result."""
        handlers: list = [] if follow else [NoRedirect()]
        if cafile:
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=cafile)))
        req = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with urllib.request.build_opener(*handlers).open(req, timeout=30) as r:
                return r.status, r.headers.get("Location", ""), r.read().decode(errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Location", ""), e.read().decode(errors="replace")
        except OSError as e:
            self.fail(f"{url}: {e}")
            return 0, "", ""

    def get(self, url: str, **kwargs) -> str:
        """Body of a request that must answer 200."""
        status, _, body = self.http(url, **kwargs)
        if status != 200:
            self.fail(f"{url}: HTTP {status}")
        return body

    def get_json(self, url: str, payload: dict | None = None, headers: dict | None = None):
        data = None if payload is None else json.dumps(payload).encode()
        return json.loads(self.get(url, data=data, headers={"Content-Type": "application/json", **(headers or {})}))

    def check_script(self, name: str) -> None:
        """One of governance/check_*.py, run on the host against the forwarded ports."""
        script = self.c.root / "governance" / name
        rc, out, err = self.c.run([sys.executable, "-I", str(script), "--env", self.c.env_file()], None, 900)
        print(out, end="")
        if rc:
            self.fail(f"{name}: {err.strip()[-400:]}")

    def ok(self, msg: str) -> None:
        print(f"ok: {msg}")

    def fail(self, msg: str) -> None:
        raise Refused(f"FAIL: {msg}")

    def sh(
        self, profile: str, target: str, script: str, *args: str, stdin: str | None = None, python: bool = False
    ) -> str:
        """Run a script in a pod; `args` are its positional parameters, so they must not hold secrets."""
        cmd = ["python", "-"] if python else ["sh", "-c", script, "sh", *args]
        argv = ["-n", ns(profile), "exec", "-i", target, "--", *cmd]
        try:
            return self.c.kubectl(*argv, stdin=script if python else stdin, timeout=600)
        except Refused as e:
            self.fail(str(e))
            return ""

    def svc_token(self) -> str:
        """Keycloak client-credentials token of svc-e2e, fetched from inside the cluster (Trino needs a login)."""  # noqa: E501
        return self.py(
            "governance",
            "deploy/audit-writer",
            script("svc_token.py"),
            KEYCLOAK_REALM=self.env["KEYCLOAK_REALM"],
            KEYCLOAK_SVC_E2E_SECRET=self.env["KEYCLOAK_SVC_E2E_SECRET"],
        ).strip()

    def trino(self, sql: str) -> str:
        config = f"access-token={self.svc_token()}\n"
        return self.sh("core", "deploy/trino-coordinator", script("trino.sh"), sql, stdin=config).strip()

    def py(self, profile: str, target: str, code: str, **env: str) -> str:
        """Run Python in a pod. It goes over stdin, and so does `env`: secrets stay out of process arguments."""
        if env:
            code = f"import os\nos.environ.update({env!r})\n{code}"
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
        self.ca()
        with forwarding(self.c, self.profiles):
            self.core()
            for name in ("etl", "governance", "bi", "ai", "obs"):
                if name in self.profiles:
                    getattr(self, name)()
            if "governance" in self.profiles:
                self.sso_signout()  # last: the apps of every profile must be up
        self.network_policies_enforced()
        self.spark_connect_token()
        self.seaweedfs_auth()
        self.dagster_login()
        self.redpanda_login()
        self.not_published()
        self.no_secret_access()
        self.pod_security()
        self.secrets_encrypted_in_etcd()
        print("k8s smoke passed: " + ", ".join(self.profiles))
