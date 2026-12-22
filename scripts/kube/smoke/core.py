"""Smoke checks of the core profile."""

from __future__ import annotations

import os

from ..common import ns
from .base import SmokeBase


class CoreSmoke(SmokeBase):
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
        if "governance" not in self.profiles:
            self.trino_refuses()
            print("skip: Trino queries (nobody can log in without Keycloak; smoke with PROFILES=etl runs them)")
            return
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

    def buckets(self) -> None:
        """The buckets of catalog-init, asked from the host with the generated key (curl signs; keys go via stdin)."""
        config = (
            f'user = "{self.env["S3_ACCESS_KEY"]}:{self.env["S3_SECRET_KEY"]}"\n'
            f'aws-sigv4 = "aws:amz:{self.env["S3_REGION"]}:s3"\n'
        )
        for bucket in (self.env["S3_BUCKET_LANDING"], self.env["S3_BUCKET_WAREHOUSE"]):
            url = self.url("seaweedfs-s3", f"/{bucket}")
            argv = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-I", "-K", "-", url]
            _, code, _ = self.c.run(argv, config, 60)
            if code.strip() != "200":
                self.fail(f"bucket {bucket}: HTTP {code.strip() or 'no answer'}")
            self.ok(f"bucket {bucket} exists")
