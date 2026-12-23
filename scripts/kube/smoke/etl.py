"""Smoke checks of the etl profile."""

from __future__ import annotations

import os

from ..common import ns
from .base import SmokeBase, script

# only the generate -> bronze -> silver -> gold chain is pinned; extra assets (e.g. iceberg_maintenance) are allowed
ASSETS = {
    "generated_orders": [],
    "landing_files": ["generated_orders"],
    "bronze_orders": ["landing_files"],
    "bronze_order_items": ["landing_files"],
    "dlt_shop_customers": [],
    "dlt_shop_products": [],
    "bronze_customers": ["dlt_shop_customers"],
    "bronze_products": ["dlt_shop_products"],
    "bronze_clickstream": [],
    "silver/orders": ["bronze_orders"],
    "silver/order_items": ["bronze_order_items"],
    "silver/customers": ["bronze_customers"],
    "silver/products": ["bronze_products"],
    "silver/clickstream": ["bronze_clickstream"],
    "gold/daily_revenue": ["silver/orders"],
    "gold/orders_by_status": ["silver/orders"],
    "gold/dim_customer": ["silver/customers"],
    "gold/dim_product": ["silver/products"],
    "gold/dim_date": ["silver/clickstream", "silver/orders"],
    "gold/fct_order_items": ["gold/dim_customer", "silver/order_items", "silver/orders"],
    "gold/fct_page_views": ["gold/dim_customer", "silver/clickstream"],
}


class EtlSmoke(SmokeBase):
    def etl(self) -> None:
        self.c.kubectl("-n", ns("etl"), "wait", "--for=condition=available", "deployment", "--all", "--timeout=600s")
        self.c.kubectl(
            "-n",
            ns("etl"),
            "wait",
            "--for=jsonpath={.status.readyReplicas}=1",
            "statefulset/redpanda",
            "--timeout=300s",
        )
        self.ok("etl deployments and redpanda ready")
        self.get(self.url("spark-ui", "/api/v1/applications"))
        self.ok("Spark UI answers")
        self.dagster()
        self.sh("etl", "deploy/dagster-daemon", script("dbt_version.sh"))
        self.ok("dbt runs in the code-location pod")
        self.sh(
            "etl",
            "deploy/dagster-daemon",
            (self.c.root / "deploy/config/dagster/smoke_etl.py").read_text(),
            python=True,
        )
        self.ok("data path (smoke_etl.py)")
        self.py("etl", "deploy/dagster-daemon", script("shop_api.py"))
        self.ok("shop API serves customers and products")
        topic = f"smoke_{os.getpid()}"
        got = self.sh("etl", "sts/redpanda", script("redpanda_roundtrip.sh"), topic).strip()
        if got != "ping":
            self.fail(f"Redpanda returned {got!r}")
        self.ok("Redpanda produce and consume on the advertised broker address")
        self.jupyter_token()
        self.py("etl", "deploy/jupyterlab", script("jupyter_clients.py"))
        self.ok("DuckDB extensions, Trino and Spark Connect work in JupyterLab")

    def dagster(self) -> None:
        url = self.url("dagster", "/graphql")
        query = "{ workspaceOrError { ... on Workspace { locationEntries { locationOrLoadError { __typename } } } } }"
        entries = self.get_json(url, {"query": query})["data"]["workspaceOrError"]["locationEntries"]
        if "RepositoryLocation" not in [(e["locationOrLoadError"] or {}).get("__typename") for e in entries]:
            self.fail(f"Dagster code location not loaded: {entries}")
        self.ok("Dagster loaded the code location")
        query = "{ assetNodes { assetKey { path } dependencyKeys { path } } }"
        got = {
            "/".join(n["assetKey"]["path"]): sorted("/".join(d["path"]) for d in n["dependencyKeys"])
            for n in self.get_json(url, {"query": query})["data"]["assetNodes"]
        }
        if bad := {k: got.get(k) for k, v in ASSETS.items() if got.get(k) != v}:
            self.fail(f"asset graph differs (key: got): {bad}")
        self.ok("asset graph generate -> bronze -> silver -> gold is loaded")

    def jupyter_token(self) -> None:
        def code(path: str, token: str | None = None) -> int:
            headers = {"Authorization": f"token {token}"} if token else {}
            return self.http(self.url("jupyterlab", path), headers=headers, follow=False)[0]

        for path, token, want in (
            ("/api/status", None, 403),
            ("/api/contents", None, 403),
            ("/api/kernels", None, 403),
            ("/api/contents", "wrong", 403),
            ("/lab", None, 302),
            ("/api/contents", self.env["JUPYTER_TOKEN"], 200),
        ):
            got = code(path, token)
            if got != want:
                self.fail(f"JupyterLab {path}: HTTP {got}, want {want}")
        self.ok("JupyterLab refuses requests without the token and serves them with it")
