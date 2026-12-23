"""Smoke checks of the bi profile."""

from __future__ import annotations

from ..common import ns
from .base import SmokeBase, script


class BiSmoke(SmokeBase):
    def bi(self) -> None:
        self.ready("bi")
        self.c.kubectl(
            "-n", ns("bi"), "wait", "--for=condition=complete", "job/bi-db", "job/superset-init", "--timeout=60s"
        )  # noqa: E501
        self.ok("bi deployments ready, bi-db and superset-init (assets imported) completed")
        self.py("bi", "deploy/superset", script("bi_health.py"))
        self.ok("Cube /readyz and Superset /health answer")
        self.get(self.url("superset", "/health"))
        self.get(self.url("cube-api", "/readyz"))
        login = {"username": "admin", "password": self.env["SUPERSET_ADMIN_PASSWORD"], "provider": "db"}
        res = self.get_json(self.url("superset", "/api/v1/security/login"), {**login, "refresh": False})
        if "access_token" not in res:
            self.fail("Superset login: no token")
        self.ok("Superset admin login returns a token; Cube REST answers on the host")
        self.cube_sql()
        self.sh("bi", "deploy/cube", "node", stdin=script("cube_connect.js"))
        self.ok("Cube reaches Trino (no persona, analyst) and refuses an unknown persona")
        self.sh("bi", "deploy/cube", "node", stdin=script("cube_agent_token.js"))
        self.ok("Cube accepts agent tokens of the four personas and refuses auditor, engineer, forged, expired ones")
        self.check_script("check_agent_token.py")

    def cube_sql(self) -> None:
        """The SQL API, from the core Postgres pod (psql); the password goes through stdin, not the argument list."""

        def login(user: str, password: str) -> str:
            port = self.env["CPORT_CUBE_SQL"]
            args = ("core", "sts/postgres", script("cube_sql_login.sh"), port, user)
            return self.sh(*args, stdin=password + "\n").strip()

        password = self.env["CUBE_SQL_PASSWORD"]
        if (got := login("analyst", password)) != "1":
            self.fail(f"Cube SQL API login as a persona: {got}")
        if login("mallory", password) == "1" or login("analyst", "wrong-password") == "1":
            self.fail("Cube SQL API accepted an unknown user or a wrong password")
        self.ok("Cube SQL API accepts a persona and rejects unknown users and wrong passwords")
