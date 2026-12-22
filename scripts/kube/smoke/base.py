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

    def sh(self, profile: str, target: str, script: str, *, stdin: str | None = None, python: bool = False) -> str:
        cmd = ["python", "-"] if python else ["sh", "-c", script]
        args = ["-n", ns(profile), "exec", "-i", target, "--", *cmd]
        try:
            return self.c.kubectl(*args, stdin=script if python else stdin, timeout=600)
        except Refused as e:
            self.fail(str(e))
            return ""

    def svc_token(self) -> str:
        """Keycloak client-credentials token of svc-e2e, fetched from inside the cluster (Trino needs a login)."""  # noqa: E501
        code = (
            "import json, urllib.parse as p, urllib.request as u\n"
            "b = p.urlencode({'grant_type': 'client_credentials', 'client_id': 'svc-e2e',"
            f" 'client_secret': {self.env['KEYCLOAK_SVC_E2E_SECRET']!r}}}).encode()\n"
            f"r = u.urlopen('http://keycloak:8080/realms/{self.env['KEYCLOAK_REALM']}/protocol/openid-connect/token', b, timeout=20)\n"  # noqa: E501
            "print(json.load(r)['access_token'])\n"
        )  # noqa: E501
        return self.py("governance", "deploy/audit-writer", code).strip()

    def trino(self, sql: str) -> str:
        script = (
            'trino --server "https://trino:${TRINO_HTTPS_PORT}" --truststore-path /etc/trino/tls/trino.pem'
            ' --access-token "$TRINO_TOKEN" --user service-account-svc-e2e --execute "$1"'
        )
        return self.c.kubectl(
            "-n", ns("core"), "exec", "deploy/trino-coordinator", "--",
            "env", f"TRINO_TOKEN={self.svc_token()}", "sh", "-c", script, "sh", sql,
        ).strip()  # fmt: skip

    def trino_refuses(self) -> None:
        """Without a token neither listener runs a query; needs no Keycloak."""
        pem = str(self.c.root / "deploy/config/trino/tls/ca.pem")
        tls = self.url("trino-https", scheme="https")
        plain = self.http(self.url("trino", "/v1/statement"), data=b"SELECT 1", headers={"X-Trino-User": "anybody"})[0]
        secure = self.http(f"{tls}/v1/statement", data=b"SELECT 1", cafile=pem)[0]
        if (plain, secure) != (403, 401):
            self.fail(f"Trino without a login: plain HTTP {plain} (want 403), HTTPS {secure} (want 401)")
        self.ok("Trino HTTPS has a verified certificate and refuses queries without a login")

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
        with forwarding(self.c, self.profiles):
            self.core()
            for name in ("etl", "governance", "bi", "ai", "obs"):
                if name in self.profiles:
                    getattr(self, name)()
        self.network_policies_enforced()
        self.not_published()
        self.no_secret_access()
        self.pod_security()
        self.secrets_encrypted_in_etcd()
        print("k8s smoke passed: " + ", ".join(self.profiles))
