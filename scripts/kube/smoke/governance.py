"""Smoke checks of the governance profile."""

from __future__ import annotations

import base64
import hashlib
import html
import http.cookiejar
import json
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request

from ..common import ns
from ..flipt import declared, flag_resource, resources
from .base import SmokeBase, script

OTHER_PERSONAS = ("analyst", "regional_analyst", "data_scientist", "auditor", "business_user")


class GovernanceSmoke(SmokeBase):
    def governance(self) -> None:
        self.ready("governance", "opensearch", "keycloak")
        self.c.kubectl("-n", ns("governance"), "wait", "--for=condition=complete", "job/governance-db", "--timeout=60s")
        self.ok("governance deployments and opensearch ready, governance-db completed")
        realm = self.env["KEYCLOAK_REALM"]
        args = ("governance", "deploy/audit-writer", script("governance_endpoints.py"))
        self.py(*args, KEYCLOAK_REALM=realm)
        self.ok("Keycloak realm and OpenMetadata; Trino HTTPS verifies the CA and refuses without a token")
        # only OpenMetadata may reach OpenSearch; the oauth2-proxies are only reached from the host (`sso`)
        self.opensearch_logins()
        self.sso()
        self.trino_logins()
        if "etl" in self.profiles:
            self.py("etl", "deploy/dagster-daemon", script("dagster_trino_login.py"))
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

    def opensearch_logins(self) -> None:
        """The auth proxy refuses OpenMetadata's pod without or with a wrong password and lets its login through."""
        got = self.sh("governance", "deploy/openmetadata", script("opensearch_logins.sh")).strip().splitlines()
        refused, health = got[:-1], got[-1] if got else ""
        if len(refused) != 3 or any(line.split()[1:2] != ["401"] for line in refused):
            self.fail(f"OpenSearch without OpenMetadata's password answered: {refused}")
        if not health.startswith("{") or json.loads(health)["status"] not in ("green", "yellow"):
            self.fail(f"OpenSearch health with OpenMetadata's login: {health}")
        self.ok("OpenSearch answers OpenMetadata and refuses it without the password or with a wrong one")

    def sso(self) -> None:
        """Keycloak issuer (host and in-cluster), the oauth2-proxy login redirects and the OpenMetadata API."""
        realm = self.env["KEYCLOAK_REALM"]
        issuer = self.url("keycloak", f"/realms/{realm}")
        discovery = f"/realms/{realm}/.well-known/openid-configuration"
        if self.get_json(self.url("keycloak", discovery))["issuer"] != issuer:
            self.fail(f"host issuer differs from {issuer}")
        args = ("governance", "deploy/audit-writer", script("keycloak_issuer.py"))
        if self.py(*args, KEYCLOAK_REALM=realm).strip() != issuer:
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
            self.proxy_admits_only(proxy, "data_engineer")
        version = self.get(self.url("openmetadata", "/api/v1/system/version"))
        self.ok(f"OpenMetadata API answers on the host: {version}")
        self.openmetadata_sso("data_engineer")
        self.polaris_console()
        self.flipt()

    def keycloak_sign_in(
        self, start: str, persona: str, jar: http.cookiejar.CookieJar | None = None
    ) -> tuple[int, str]:
        """Signs a persona in the way the browser does; (status, URL) of the page the redirects end on. A given `jar`
        keeps the session's cookies."""
        # Keycloak marks its cookies Secure; a browser sends them to http://localhost, so this jar does too
        jar = http.cookiejar.CookieJar() if jar is None else jar
        jar.set_policy(http.cookiejar.DefaultCookiePolicy(secure_protocols=("http", "https")))
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        try:
            with browser.open(start, timeout=30) as r:
                page, login_url = r.read().decode(errors="replace"), r.url
            action = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page)
            if not (login_url.startswith(self.url("keycloak", "/realms/")) and action):
                self.fail(f"sign-in as {persona}: no Keycloak login form at {login_url.split('?')[0]}")
            password = self.env[f"KEYCLOAK_PERSONA_PASSWORD_{persona.upper()}"]
            form = urllib.parse.urlencode({"username": persona, "password": password}).encode()
            with browser.open(html.unescape(action.group(1)), form, timeout=60) as r:
                return r.status, r.url
        except urllib.error.HTTPError as e:  # the proxy answers its callback with 403 for a persona it refuses
            return e.code, e.url
        except OSError as e:
            self.fail(f"sign-in as {persona}: {e}")
            return 0, ""

    def proxy_admits_only(self, proxy: str, admitted: str) -> None:
        """`admitted` reaches the upstream through the proxy; every other persona gets 403 (issue #355)."""
        start = self.url(proxy, "/oauth2/start?rd=/")
        jar = http.cookiejar.CookieJar()
        status, url = self.keycloak_sign_in(start, admitted, jar)
        if status != 200 or not url.startswith(self.url(proxy, "/")):
            self.fail(
                f"{proxy}: {admitted} got HTTP {status} at {url.split('?')[0]}, want to be admitted "
                "(a stack installed before #355 needs `python3 governance/apply_realm.py`)"
            )
        self.accepts_other_cookies(proxy, jar)
        for persona in OTHER_PERSONAS:
            status, url = self.keycloak_sign_in(start, persona)
            if status != 403 or not url.startswith(self.url(proxy, "/oauth2/callback")):
                self.fail(f"{proxy}: {persona} got HTTP {status} at {url.split('?')[0]}, want 403")
        self.ok(f"{proxy} admits {admitted} and refuses {', '.join(OTHER_PERSONAS)}")

    def accepts_other_cookies(self, proxy: str, jar: http.cookiejar.CookieJar) -> None:
        """Cookies ignore the port, so a browser sends those of every UI on localhost to each of them (#424)."""
        # a page the upstream answers 200 itself: JupyterLab redirects "/"
        url = self.url(proxy, "/api" if proxy.endswith("jupyter") else "/")
        request = urllib.request.Request(url)
        jar.add_cookie_header(request)
        others = [f"other{i}={'x' * 3900}" for i in range(3)]  # about what the other UIs add
        cookies = "; ".join([request.get_header("Cookie", ""), *others])
        # a redirect is not followed: a lost session would end on the login page, which also answers 200
        status, _, _ = self.http(url, headers={"Cookie": cookies}, follow=False)
        if status != 200:
            self.fail(f"{proxy}: HTTP {status} with the cookies of the other UIs, want 200")

    def flipt(self) -> None:
        """Only data_engineer reaches Flipt's UI, without a second sign-in; evaluation needs no credential and
        management does; every declared flag exists in its group; another origin cannot change one (ADR-0018)."""
        groups = declared(self.c.root)
        api = f"http://127.0.0.1:{self.ports['container']['flipt']}"
        self.ready("core", "flipt")
        wanted = [(group["key"], name) for group, found in groups for name in found]
        got = self.sh(
            "core",
            "statefulset/flipt",
            'while read -r namespace name; do wget -q -O - --header "Content-Type: application/json"'
            ' --header "X-Flipt-Namespace: $namespace" --post-data "$1" "$2/$name"; echo; done',
            json.dumps({"context": {"targetingKey": "smoke"}}),
            f"{api}/ofrep/v1/evaluate/flags",
            stdin="".join(f"{namespace} {name}\n" for namespace, name in wanted),
        )
        answered = [json.loads(line).get("key") for line in got.splitlines() if line]
        if answered != [name for _, name in wanted]:
            self.fail(f"flipt: {len(answered)} of {len(wanted)} flags evaluate without a credential: {got[-300:]}")
        status = self.sh(
            "core",
            "statefulset/flipt",
            'wget -S -q -O /dev/null "$1" 2>&1 || true',
            f"{api}/api/v2/environments",
        )
        if "401" not in status:
            self.fail(f"flipt: management without the token answers {status.strip()[:200]}, want 401")
        self.ok(
            f"Flipt evaluates all {len(wanted)} flags of {len(groups)} groups without a credential and refuses"
            " management without the token"
        )

        self.proxy_admits_only("flipt", "data_engineer")
        jar = http.cookiejar.CookieJar()
        self.keycloak_sign_in(self.url("flipt", "/oauth2/start?rd=/"), "data_engineer", jar)
        request = urllib.request.Request(self.url("flipt", "/"))
        jar.add_cookie_header(request)
        cookie = {"Cookie": request.get_header("Cookie", "")}
        self.get(self.url("flipt", "/auth/v1/self"), headers=cookie)  # the token is added: the UI asks for no sign-in
        group, found = groups[0]
        url = self.url("flipt", resources(group["key"]))
        self.get(f"{url}/flipt.core.Flag", headers=cookie)
        # a page of another UI on localhost is the same site, so the browser does send the cookie with its requests
        other = {**cookie, "Origin": self.url("jupyterlab"), "Sec-Fetch-Site": "same-site"}
        other["Content-Type"] = "text/plain"  # what a page may send without asking first
        first = next(iter(found))
        body = json.dumps(flag_resource(first, found[first])).encode()
        status, _, _ = self.http(url, data=body, headers=other)
        if status != 403:
            self.fail(f"flipt: a change from another origin answers HTTP {status}, want 403")
        own = {**cookie, "Origin": self.url("flipt"), "Sec-Fetch-Site": "same-origin"}
        status, _, _ = self.http(url, data=body, headers=own)
        if status != 409:  # reaches Flipt, which has the flag already
            self.fail(f"flipt: a change from its own origin answers HTTP {status}, want 409")
        self.ok("Flipt UI: data_engineer without a second sign-in; a change from another origin is refused (403)")

    def polaris_console(self) -> None:
        """The console is served, Keycloak is its only sign-in, and Polaris gives each user what ADR-0016 says."""
        console = self.url("polaris-console")
        self.get(f"{console}/")
        if '"VITE_OIDC_CLIENT_ID": "polaris-console"' not in self.get(f"{console}/config.js"):
            self.fail("polaris console: config.js has no OIDC client (rerun make up)")
        # no spelling of the token endpoint may reach Polaris, which answers 401 to these credentials
        for path in (
            "oauth/tokens",
            "oauth/tokens/",
            "oauth/tokens;a=b",
            "oauth;a=b/tokens",
            "%6Fauth/tokens",
            "oauth%3Ba=b/tokens",
            "/oauth//tokens",
        ):
            form = b"grant_type=client_credentials&client_id=nobody&client_secret=wrong"
            status, _, _ = self.http(f"{console}/api/catalog/v1/{path}", data=form)
            if status != 404:
                self.fail(f"polaris console: client credential sign-in at {path} answers HTTP {status}, want 404")
        catalogs = "/api/management/v1/catalogs"
        principals = "/api/management/v1/principals"
        gold = f"/api/catalog/v1/{self.env['POLARIS_CATALOG']}/namespaces/gold/tables"
        for persona, want in (
            ("data_engineer", {catalogs: 200, principals: 200, gold: 200}),
            ("data_scientist", {catalogs: 403, principals: 403, gold: 200}),
            ("analyst", {catalogs: 401, gold: 401}),  # no Polaris principal
        ):
            headers = {"Authorization": f"Bearer {self.console_token(persona)}"}
            for path, code in want.items():
                status, _, _ = self.http(console + path, headers=headers)
                if status != code:
                    self.fail(f"polaris console: {persona} got HTTP {status} from {path}, want {code}")
        # a token of another client has no `polaris` audience, whoever it names
        form = {
            "grant_type": "password",
            "client_id": "lakehouse-cli",
            "username": "data_engineer",
            "password": self.env["KEYCLOAK_PERSONA_PASSWORD_DATA_ENGINEER"],
            "scope": "openid",
        }
        headers = {"Authorization": f"Bearer {self.keycloak_token(form)}"}
        status, _, _ = self.http(console + catalogs, headers=headers)
        if status != 401:
            self.fail(f"polaris console: a lakehouse-cli token got HTTP {status}, want 401")
        self.ok("Polaris Console: Keycloak sign-in; engineer administers, scientist reads gold, others are refused")

    def keycloak_token(self, form: dict[str, str]) -> str:
        url = self.url("keycloak", f"/realms/{self.env['KEYCLOAK_REALM']}/protocol/openid-connect/token")
        return json.loads(self.get(url, data=urllib.parse.urlencode(form).encode()))["access_token"]

    def console_token(self, persona: str) -> str:
        """The console's sign-in: authorization code with PKCE, as the browser does it."""
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        redirect = self.url("polaris-console", "/auth/callback")
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": "polaris-console",
                "redirect_uri": redirect,
                "scope": "openid",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        auth = self.url("keycloak", f"/realms/{self.env['KEYCLOAK_REALM']}/protocol/openid-connect/auth?{query}")
        status, url = self.keycloak_sign_in(auth, persona)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("code")
        if status != 200 or not (url.startswith(redirect) and code):
            self.fail(
                f"polaris console: sign-in as {persona} ended with HTTP {status} at {url.split('?')[0]} "
                "(a stack installed before #432 needs `python3 governance/apply_realm.py`)"
            )
        form = {
            "grant_type": "authorization_code",
            "client_id": "polaris-console",
            "code": code[0],
            "redirect_uri": redirect,
            "code_verifier": verifier,
        }
        return self.keycloak_token(form)

    def openmetadata_sso(self, persona: str) -> None:
        """A persona signs in to OpenMetadata the way the browser does (issue #260); password login is off."""
        om = self.url("openmetadata")
        body = json.dumps({"email": "admin@open-metadata.org", "password": "YWRtaW4="}).encode()  # admin:admin
        status, _, _ = self.http(f"{om}/api/v1/users/login", data=body, headers={"Content-Type": "application/json"})
        if status != 403:
            self.fail(f"OpenMetadata password login: HTTP {status}, want 403")
        query = urllib.parse.urlencode({"redirectUri": f"{om}/auth/callback"})
        status, url = self.keycloak_sign_in(f"{om}/api/v1/auth/login?{query}", persona)
        back = urllib.parse.urlsplit(url)
        token = urllib.parse.parse_qs(back.fragment or back.query).get("id_token", [""])[0]
        if not token:
            self.fail(f"OpenMetadata sign-in: HTTP {status}, no token at {back.path}")
        user = self.get_json(f"{om}/api/v1/users/loggedInUser", headers={"Authorization": f"Bearer {token}"})
        if user.get("name") != persona or user.get("isAdmin"):
            self.fail(f"OpenMetadata signed in {user.get('name')} (admin: {user.get('isAdmin')}), want {persona}")
        self.ok(f"persona {persona} signs in to OpenMetadata through Keycloak; password login is refused")

    def trino_logins(self) -> None:
        pem = str(self.c.root / "deploy/config/tls/ca.pem")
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
        pem = str(self.c.root / "deploy/config/tls/ca.pem")
        tls = self.url("trino-https", scheme="https")
        plain = self.http(self.url("trino", "/v1/statement"), data=b"SELECT 1", headers={"X-Trino-User": "anybody"})[0]
        secure = self.http(f"{tls}/v1/statement", data=b"SELECT 1", cafile=pem)[0]
        if (plain, secure) != (403, 401):
            self.fail(f"Trino without a login: plain HTTP {plain} (want 403), HTTPS {secure} (want 401)")
        self.ok("Trino HTTPS has a verified certificate and refuses queries without a login")

    def metadata(self) -> None:
        """PII tags and lineage in OpenMetadata (governance/ingest.py --verify); skipped before the first ingestion."""
        source = (self.c.root / "governance" / "ingest.py").read_text()
        env = {
            "INGEST_SOURCE": source,
            "KEYCLOAK_SVC_OM_INGEST_SECRET": self.env["KEYCLOAK_SVC_OM_INGEST_SECRET"],
        }
        print(self.py("governance", "deploy/audit-writer", script("metadata_verify.py"), **env), end="")
