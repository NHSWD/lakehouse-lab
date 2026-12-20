"""Smoke checks of the governance profile."""

from __future__ import annotations

from ..common import ns
from .base import SmokeBase


class GovernanceSmoke(SmokeBase):
    def governance(self) -> None:
        self.ready("governance", "opensearch", "keycloak")
        self.c.kubectl("-n", ns("governance"), "wait", "--for=condition=complete", "job/governance-db", "--timeout=60s")
        self.ok("governance deployments and opensearch ready, governance-db completed")
        realm = self.env["KEYCLOAK_REALM"]
        code = (
            "import json, os, ssl, urllib.error, urllib.request as u\n"
            "g = lambda url, **k: u.urlopen(url, timeout=20, **k).read().decode()\n"
            f"d = json.loads(g('http://keycloak:8080/realms/{realm}/.well-known/openid-configuration'))\n"
            "assert d['token_endpoint'].endswith('/protocol/openid-connect/token'), d\n"
            "assert json.loads(g('http://openmetadata:8585/api/v1/system/version'))['version']\n"
            "assert json.loads(g('http://opensearch:9200/_cluster/health'))['status'] in ('green', 'yellow')\n"
            "for p in ('dagster', 'jupyter'):\n    assert g(f'http://oauth2-proxy-{p}:4180/ping') == 'OK'\n"
            "ctx = ssl.create_default_context(cafile='/etc/trino-tls/trino.pem')\n"
            "req = u.Request('https://trino:8443/v1/statement', data=b'SELECT 1', headers={'X-Trino-User': 'x'})\n"
            "try:\n    u.urlopen(req, timeout=20, context=ctx)\n    raise SystemExit('Trino HTTPS answered without a token')\n"  # noqa: E501
            "except urllib.error.HTTPError as e:\n    assert e.code == 401, e.code\n"
        )
        self.py("governance", "deploy/audit-writer", code)
        self.ok(
            "Keycloak realm, OpenMetadata, OpenSearch, both oauth2-proxy; Trino HTTPS verifies the CA and refuses without a token"  # noqa: E501
        )  # noqa: E501
