"""Smoke checks of the bi profile."""

from __future__ import annotations

from pathlib import Path

from ..common import ns
from .base import SmokeBase


class BiSmoke(SmokeBase):
    def bi(self) -> None:
        self.ready("bi")
        self.c.kubectl(
            "-n", ns("bi"), "wait", "--for=condition=complete", "job/bi-db", "job/superset-init", "--timeout=60s"
        )  # noqa: E501
        self.ok("bi deployments ready, bi-db and superset-init (assets imported) completed")
        code = (
            "import urllib.request as u\n"
            "for url in ('http://cube:4000/readyz', 'http://localhost:8088/health'):\n"
            "    assert u.urlopen(url, timeout=20).status == 200, url\n"
        )
        self.py("bi", "deploy/superset", code)
        self.ok("Cube /readyz and Superset /health answer")
        self.get(self.url("superset", "/health"))
        self.get(self.url("cube-api", "/readyz"))
        login = {"username": "admin", "password": self.env["SUPERSET_ADMIN_PASSWORD"], "provider": "db"}
        res = self.get_json(self.url("superset", "/api/v1/security/login"), {**login, "refresh": False})
        if "access_token" not in res:
            self.fail("Superset login: no token")
        self.ok("Superset admin login returns a token; Cube REST answers on the host")
        if "governance" not in self.profiles:
            print("skip: Cube SQL API and Cube to Trino checks (Cube logs in to Keycloak; add the etl profile)")
            return
        self.cube_sql()
        here = Path(__file__).parent
        self.sh("bi", "deploy/cube", "node", stdin=(here / "cube_connect.js").read_text())
        self.ok("Cube reaches Trino (no persona, analyst) and refuses an unknown persona")
        self.sh("bi", "deploy/cube", "node", stdin=(here / "cube_agent_token.js").read_text())
        self.ok("Cube accepts agent tokens of the four personas and refuses auditor, engineer, forged, expired ones")
        self.check_script("check_agent_token.py")

    def cube_sql(self) -> None:
        """The SQL API, from the core Postgres pod (psql); the password goes through stdin, not the argument list."""

        def login(user: str, password: str) -> str:
            script = (
                "read -r PGPASSWORD; export PGPASSWORD; psql "
                f'"host=cube port={self.env["CPORT_CUBE_SQL"]} user={user} dbname=cube connect_timeout=10"'
                " -Atc 'SELECT 1' 2>&1 | tail -1"
            )
            return self.sh("core", "sts/postgres", script, stdin=password + "\n").strip()

        password = self.env["CUBE_SQL_PASSWORD"]
        if (got := login("analyst", password)) != "1":
            self.fail(f"Cube SQL API login as a persona: {got}")
        if login("mallory", password) == "1" or login("analyst", "wrong-password") == "1":
            self.fail("Cube SQL API accepted an unknown user or a wrong password")
        self.ok("Cube SQL API accepts a persona and rejects unknown users and wrong passwords")
