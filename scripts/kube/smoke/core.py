"""Smoke checks of the core profile."""

from __future__ import annotations

import http.cookiejar
import json
import os
import urllib.parse
import urllib.request

from ..common import ns
from ..portal import catalogue
from .base import SmokeBase


class CoreSmoke(SmokeBase):
    def ca(self) -> None:
        """The lab CA can sign (ADR-0015)."""
        self.c.kubectl("wait", "--for=condition=Ready", "clusterissuer/lakehouse-ca", "--timeout=120s")
        self.ok("ClusterIssuer lakehouse-ca is Ready")
        wait = ("wait", "--for=condition=Ready", "certificate/trino", "--timeout=120s")
        self.c.kubectl("-n", ns("core"), *wait)
        self.ok("Certificate trino is Ready")

    def core(self) -> None:
        self.c.kubectl("-n", ns("core"), "wait", "--for=condition=available", "deployment", "--all", "--timeout=300s")
        self.c.kubectl(
            "-n",
            ns("core"),
            "wait",
            "--for=jsonpath={.status.readyReplicas}=1",
            "statefulset/postgres",
            "--timeout=300s",
        )
        self.ok("deployments and postgres ready")
        self.c.kubectl(
            "-n",
            ns("core"),
            "wait",
            "--for=condition=complete",
            "job/polaris-bootstrap",
            "job/polaris-catalog-init",
            "--timeout=300s",
        )
        self.ok("polaris-bootstrap and polaris-catalog-init completed")
        self.buckets()
        cat = self.env["POLARIS_CATALOG"]
        sch = f"smoke_{os.getpid()}"
        self.trino(f"CREATE SCHEMA {cat}.{sch}")
        self.trino(f"CREATE TABLE {cat}.{sch}.t AS SELECT * FROM (VALUES (1, 2.5e0), (2, 3.5e0)) v(id, x)")
        res = self.trino(f"SELECT count(*), sum(x) FROM {cat}.{sch}.t")
        if res != '"2","6.0"':
            self.fail(f"SELECT returned {res}")
        self.ok(f"Trino CREATE SCHEMA, CTAS and SELECT through Polaris and SeaweedFS: {res}")
        self.trino(f"DROP TABLE {cat}.{sch}.t")
        self.trino(f"DROP SCHEMA {cat}.{sch}")
        shown = self.trino(f"SHOW SCHEMAS FROM {cat}")
        for s in ("bronze", "silver", "gold"):
            if f'"{s}"' not in shown.splitlines():
                self.fail(f"namespace {s} missing")
        self.ok("namespaces bronze, silver, gold; table dropped with purge")
        self.vending()
        self.portal()

    def portal(self) -> None:
        """Without a session the overview page is not served, the signed-out page is; a persona without any role of its
        own gets in, and the catalogue has the host ports of deploy/ports.toml (ADR-0017)."""
        keycloak = self.url("keycloak", "/realms/")
        for path in ("/", "/services.json", "/app.js"):
            status, location, _ = self.http(self.url("portal", path), follow=False)
            if status != 302 or not location.startswith(keycloak):
                self.fail(f"portal: {path} without a session: HTTP {status}, want a redirect to Keycloak's sign-in")
        for path in ("/signout.html", "/signout.js", "/session.js", "/signout.json", "/style.css"):
            self.get(self.url("portal", path), follow=False)
        jar = http.cookiejar.CookieJar()
        status, url = self.keycloak_sign_in(self.url("portal", "/"), "analyst", jar)
        if status != 200 or url != self.url("portal", "/"):
            self.fail(
                f"portal: analyst got HTTP {status} at {url.split('?')[0]}, want the overview page "
                "(a stack installed before #447 needs `python3 governance/apply_realm.py`)"
            )
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        try:
            with browser.open(self.url("portal", "/services.json"), timeout=30) as r:
                served = json.loads(r.read())
            with browser.open(self.url("portal", "/oauth2/userinfo"), timeout=30) as r:
                who = json.loads(r.read()).get("preferredUsername")
        except (OSError, ValueError) as e:
            self.fail(f"portal: signed in as analyst: {e}")
        if served != catalogue(self.c.root, self.ports):
            self.fail("portal: services.json is not the catalogue with the ports of deploy/ports.toml (rerun make up)")
        if who != "analyst":
            self.fail(f"portal: /oauth2/userinfo names {who!r}, want 'analyst' (the page shows it)")
        self.accepts_other_cookies("portal", jar)
        self.ok("overview page: served after sign-in only, to any persona; the signed-out page is open")

    def s3(self, path: str, key: str, secret: str, *, token: str = "", service: str = "s3", args=()) -> str:
        """HTTP status of a signed request to SeaweedFS from the host (curl signs; the keys go over stdin)."""
        config = f'user = "{key}:{secret}"\naws-sigv4 = "aws:amz:{self.env["S3_REGION"]}:{service}"\n'
        if token:
            config += f'header = "x-amz-security-token: {token}"\n'
        argv = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", *args, "-K", "-"]
        _, code, _ = self.c.run([*argv, self.url("seaweedfs-s3", path)], config, 60)
        return code.strip() or "no answer"

    def expect(self, label: str, got: str, want: str = "200") -> None:
        if got != want:
            self.fail(f"{label}: HTTP {got}, expected {want}")
        self.ok(f"{label}: {got}")

    def buckets(self) -> None:
        """The buckets of catalog-init: the client key reaches the raw-file and checkpoint buckets and not the table
        bucket, and it cannot turn itself into another session (ADR-0014)."""
        client = (self.env["S3_ACCESS_KEY"], self.env["S3_SECRET_KEY"])
        admin = (self.env["S3_ADMIN_ACCESS_KEY"], self.env["S3_ADMIN_SECRET_KEY"])
        for name in ("S3_BUCKET_LANDING", "S3_BUCKET_CHECKPOINTS"):
            bucket = self.env[name]
            self.expect(f"client key, bucket {bucket}", self.s3(f"/{bucket}", *client, args=["-I"]))
        tables = self.env["S3_BUCKET_WAREHOUSE"]
        self.expect(f"admin key, bucket {tables}", self.s3(f"/{tables}", *admin, args=["-I"]))
        self.expect(f"client key, list bucket {tables}", self.s3(f"/{tables}?list-type=2", *client), "403")
        sts = ["--data", "Action=AssumeRole&Version=2011-06-15&RoleSessionName=smoke"]
        self.expect("client key, STS AssumeRole", self.s3("/", *client, service="sts", args=sts), "403")

    def polaris(self, path: str, token: str) -> tuple[int, dict]:
        """A catalog request from the host that asks for vended credentials."""
        url = self.url("polaris-api", f"/api/catalog/v1/{self.env['POLARIS_CATALOG']}{path}")
        headers = {"Authorization": f"Bearer {token}", "X-Iceberg-Access-Delegation": "vended-credentials"}
        status, _, body = self.http(url, headers=headers)
        return status, json.loads(body) if status == 200 else {}

    def polaris_token(self, who: str) -> str:
        form = {
            "grant_type": "client_credentials",
            "client_id": self.env[f"POLARIS_{who}_CLIENT_ID"],
            "client_secret": self.env[f"POLARIS_{who}_CLIENT_SECRET"],
            "scope": "PRINCIPAL_ROLE:ALL",
        }
        url = self.url("polaris-api", "/api/catalog/v1/oauth/tokens")
        return json.loads(self.get(url, data=urllib.parse.urlencode(form).encode()))["access_token"]

    def vending(self) -> None:
        """`data_scientist` (read on gold only) gets credentials for a gold table that read that table and nothing of a
        silver table: neither through the catalog nor on the files (ADR-0014)."""
        cat, name = self.env["POLARIS_CATALOG"], f"smoke_vend_{os.getpid()}"
        client = (self.env["S3_ACCESS_KEY"], self.env["S3_SECRET_KEY"])
        try:
            for schema in ("gold", "silver"):
                self.trino(f"CREATE TABLE {cat}.{schema}.{name} AS SELECT 1 AS id")
            engineer, scientist = self.polaris_token("PIPELINE"), self.polaris_token("DATA_SCIENTIST")
            silver_path = f"/namespaces/silver/tables/{name}"
            status, silver = self.polaris(silver_path, engineer)
            if status != 200:
                self.fail(f"engineering load of silver.{name}: HTTP {status}")
            status, gold = self.polaris(f"/namespaces/gold/tables/{name}", scientist)
            if status != 200 or "s3.session-token" not in gold.get("config", {}):
                self.fail(f"data_scientist load of gold.{name}: HTTP {status}, no vended credentials")
            config = gold["config"]
            keys = (config["s3.access-key-id"], config["s3.secret-access-key"])
            token = config["s3.session-token"]
            own = "/" + gold["metadata-location"].removeprefix("s3://")
            other = "/" + silver["metadata-location"].removeprefix("s3://")
            tables = self.env["S3_BUCKET_WAREHOUSE"]
            self.expect("data_scientist reads a file of its gold table", self.s3(own, *keys, token=token))
            cases = {
                "reads a file of a silver table": (other, []),
                "lists the table bucket": (f"/{tables}?list-type=2", []),
                "writes into its gold table": (f"{own}.smoke", ["-X", "PUT", "--data", "x"]),
            }
            for label, (path, args) in cases.items():
                got = self.s3(path, *keys, token=token, args=args)
                self.expect(f"data_scientist {label} with the gold credentials", got, "403")
            for path in (silver_path, f"{silver_path}/credentials"):
                status, _ = self.polaris(path, scientist)
                self.expect(f"data_scientist GET {path}", str(status), "403")
            self.expect("client key reads a file of a table", self.s3(other, *client), "403")
        finally:
            for schema in ("gold", "silver"):
                self.trino(f"DROP TABLE IF EXISTS {cat}.{schema}.{name}")
