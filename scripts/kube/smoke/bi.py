"""Smoke checks of the bi profile."""

from __future__ import annotations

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
