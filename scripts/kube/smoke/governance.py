"""Smoke checks of the governance profile."""

from __future__ import annotations

import html
import http.cookiejar
import json
import re
import urllib.parse
import urllib.request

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
            "ctx = ssl.create_default_context(cafile='/etc/trino-tls/ca.pem')\n"
            "req = u.Request('https://trino:8443/v1/statement', data=b'SELECT 1', headers={'X-Trino-User': 'x'})\n"
            "try:\n    u.urlopen(req, timeout=20, context=ctx)\n    raise SystemExit('Trino HTTPS answered without a token')\n"  # noqa: E501
            "except urllib.error.HTTPError as e:\n    assert e.code == 401, e.code\n"
        )
        self.py("governance", "deploy/audit-writer", code)
        self.ok("Keycloak realm and OpenMetadata; Trino HTTPS verifies the CA and refuses without a token")
        # only OpenMetadata may reach OpenSearch; the oauth2-proxies are only reached from the host (`sso`)
        health = self.sh("governance", "deploy/openmetadata", "wget -qO- http://opensearch:9200/_cluster/health")
        if json.loads(health)["status"] not in ("green", "yellow"):
            self.fail(f"OpenSearch health: {health}")
        self.ok("OpenSearch answers OpenMetadata")
        self.sso()
        self.trino_logins()
        if "etl" in self.profiles:
            code = (
                "import sys; sys.path.insert(0, '/opt/dagster/code')\nfrom orchestration import trino_auth\n"
                "c = trino_auth.connect('svc-dagster').cursor()\n"
                "c.execute('SELECT 1')\nassert c.fetchall() == [[1]]\n"
            )
            self.py("etl", "deploy/dagster-daemon", code)
            self.ok("Python Trino client from the Dagster pod logs in as svc-dagster")
        silver = self.trino(
            f"SELECT count(*) FROM {self.env['POLARIS_CATALOG']}.information_schema.tables"
            " WHERE table_schema = 'silver' AND table_name = 'customers'"
        )
        if silver == '"1"':
            self.check_script("check_personas.py")
        else:
            print("skip: persona checks (silver customers table missing; load the M2 data first)")
        self.check_script("check_audit.py")
        self.metadata()

    def sso(self) -> None:
        """Keycloak issuer (host and in-cluster), the oauth2-proxy login redirects and the OpenMetadata API."""
        realm = self.env["KEYCLOAK_REALM"]
        issuer = self.url("keycloak", f"/realms/{realm}")
        discovery = f"/realms/{realm}/.well-known/openid-configuration"
        if self.get_json(self.url("keycloak", discovery))["issuer"] != issuer:
            self.fail(f"host issuer differs from {issuer}")
        code = f"import json, urllib.request as u\nprint(json.load(u.urlopen('http://keycloak:8080{discovery}'))['issuer'])\n"  # noqa: E501
        if self.py("governance", "deploy/audit-writer", code).strip() != issuer:
            self.fail(f"in-cluster issuer differs from {issuer}")
        if "keys" not in self.get_json(f"{issuer}/protocol/openid-connect/certs"):
            self.fail("no JWKS")
        self.ok(f"same issuer {issuer} from the host and in the cluster, JWKS served")
        auth = f"{issuer}/protocol/openid-connect/auth"
        for name in ("dagster", "jupyter"):
            proxy = f"oauth2-proxy-{name}"
            status, location, _ = self.http(self.url(proxy, "/"), follow=False)
            if status not in (302, 403) or not ("/oauth2/start" in location or location.startswith(auth)):
                self.fail(f"proxy {name}: expected a redirect to the login, got HTTP {status} {location}")
            _, location, _ = self.http(self.url(proxy, "/oauth2/start?rd=/"), follow=False)
            if not (location.startswith(auth) and f"client_id={proxy}" in location):
                self.fail(f"proxy {name}: login redirect is {location}")
            self.get(location)
            self.ok(f"SSO proxy {name} redirects to the Keycloak login")
        version = self.get(self.url("openmetadata", "/api/v1/system/version"))
        self.ok(f"OpenMetadata API answers on the host: {version}")
        self.openmetadata_sso("data_engineer")

    def openmetadata_sso(self, persona: str) -> None:
        """A persona signs in to OpenMetadata the way the browser does (issue #260); password login is off."""
        om = self.url("openmetadata")
        body = json.dumps({"email": "admin@open-metadata.org", "password": "YWRtaW4="}).encode()  # admin:admin
        status, _, _ = self.http(f"{om}/api/v1/users/login", data=body, headers={"Content-Type": "application/json"})
        if status != 403:
            self.fail(f"OpenMetadata password login: HTTP {status}, want 403")
        # Keycloak marks its cookies Secure; a browser sends them to http://localhost, so this jar does too
        policy = http.cookiejar.DefaultCookiePolicy(secure_protocols=("http", "https"))
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar(policy)))
        try:
            query = urllib.parse.urlencode({"redirectUri": f"{om}/auth/callback"})
            with browser.open(f"{om}/api/v1/auth/login?{query}", timeout=30) as r:
                page, login_url = r.read().decode(errors="replace"), r.url
            action = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page)
            if not (login_url.startswith(self.url("keycloak", "/realms/")) and action):
                self.fail(f"OpenMetadata sign-in: no Keycloak login form at {login_url.split('?')[0]}")
            password = self.env[f"KEYCLOAK_PERSONA_PASSWORD_{persona.upper()}"]
            form = urllib.parse.urlencode({"username": persona, "password": password}).encode()
            with browser.open(html.unescape(action.group(1)), form, timeout=60) as r:
                back = urllib.parse.urlsplit(r.url)
            token = urllib.parse.parse_qs(back.fragment or back.query).get("id_token", [""])[0]
            if not token:
                self.fail(f"OpenMetadata sign-in: no token at {back.path}")
        except OSError as e:
            self.fail(f"OpenMetadata sign-in: {e}")
        user = self.get_json(f"{om}/api/v1/users/loggedInUser", headers={"Authorization": f"Bearer {token}"})
        if user.get("name") != persona or user.get("isAdmin"):
            self.fail(f"OpenMetadata signed in {user.get('name')} (admin: {user.get('isAdmin')}), want {persona}")
        self.ok(f"persona {persona} signs in to OpenMetadata through Keycloak; password login is refused")

    def trino_logins(self) -> None:
        pem = str(self.c.root / "deploy/config/trino/tls/ca.pem")
        tls = self.url("trino-https", scheme="https")
        info = json.loads(self.get(f"{tls}/v1/info", cafile=pem))
        if info.get("starting") is not False:
            self.fail(f"Trino HTTPS info: {info}")
        self.get(self.url("trino", "/v1/info"))
        self.trino_refuses()
        res = self.trino(f"SELECT count(*) FROM {self.env['POLARIS_CATALOG']}.information_schema.schemata")
        self.ok(f"svc-e2e logs in through Keycloak and queries Trino over HTTPS: {res} schemas")

    def trino_refuses(self) -> None:
        """Without a token neither listener runs a query."""
        pem = str(self.c.root / "deploy/config/trino/tls/ca.pem")
        tls = self.url("trino-https", scheme="https")
        plain = self.http(self.url("trino", "/v1/statement"), data=b"SELECT 1", headers={"X-Trino-User": "anybody"})[0]
        secure = self.http(f"{tls}/v1/statement", data=b"SELECT 1", cafile=pem)[0]
        if (plain, secure) != (403, 401):
            self.fail(f"Trino without a login: plain HTTP {plain} (want 403), HTTPS {secure} (want 401)")
        self.ok("Trino HTTPS has a verified certificate and refuses queries without a login")

    def metadata(self) -> None:
        """PII tags and lineage in OpenMetadata (governance/ingest.py --verify); skipped before the first ingestion."""
        source = (self.c.root / "governance" / "ingest.py").read_text()
        code = (
            f"g = {{'__name__': 'ingest'}}\nexec(compile({source!r}, 'ingest.py', 'exec'), g)\n"
            "import os, sys\napi = 'http://openmetadata-server:8585/api'\nos.environ['OPENMETADATA_API'] = api\n"
            f"os.environ['KEYCLOAK_SVC_OM_INGEST_SECRET'] = {self.env['KEYCLOAK_SVC_OM_INGEST_SECRET']!r}\n"
            "h = {'Authorization': 'Bearer ' + g['om_token'](api)}\n"
            "try:\n    g['request']('GET', api + '/v1/services/databaseServices/name/' + g['TRINO_SERVICE'], headers=h)\n"  # noqa: E501
            "except RuntimeError as e:\n    if 'HTTP 404' not in str(e):\n        raise\n"
            "    print('skip: metadata checks (no ingested Trino service; run make demo-m2, make metadata-ingest)')\n"
            "else:\n    sys.exit(g['verify']())\n"
        )
        print(self.py("governance", "deploy/audit-writer", code), end="")
