"""Smoke checks of the etl profile."""

from __future__ import annotations

import os

from ..common import ns
from .base import SmokeBase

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
        self.sh("etl", "deploy/dagster-daemon", "dbt --version >/dev/null")
        self.ok("dbt runs in the code-location pod")
        self.sh(
            "etl",
            "deploy/dagster-daemon",
            (self.c.root / "deploy/config/dagster/smoke_etl.py").read_text(),
            python=True,
        )
        self.ok("data path (smoke_etl.py)")
        shop = (
            "import json, os, time, urllib.error, urllib.request\nbase = os.environ['SHOP_API_URL']\n"
            "def total(e):\n"
            "    for _ in range(3):  # the shop API answers 429 on every Nth request\n"
            "        try:\n"
            "            return json.load(urllib.request.urlopen(f'{base}/{e}?page_size=1', timeout=10))['total']\n"
            "        except urllib.error.HTTPError as err:\n"
            "            if err.code != 429:\n"
            "                raise\n"
            "            time.sleep(int(err.headers.get('Retry-After', '1')))\n"
            "    raise SystemExit(f'{e}: still 429')\n"
            "for e, want in (('customers', 2020), ('products', 505)):\n"
            "    t = total(e)\n"
            "    assert t == want, (e, t)\n"
        )
        self.sh("etl", "deploy/dagster-daemon", shop, python=True)
        self.ok("shop API serves customers and products")
        topic = f"smoke_{os.getpid()}"
        rpk2 = 'rpk -X brokers="$KAFKA_BROKERS" '
        got = self.sh(
            "etl",
            "sts/redpanda",
            f"{rpk2}topic create {topic} -p 3 >/dev/null && "
            f'printf "ping\\n" | {rpk2}topic produce {topic} >/dev/null && '
            f"{rpk2}topic consume {topic} -n 1 -o start -f '%v'; {rpk2}topic delete {topic} >/dev/null",
        ).strip()
        if got != "ping":
            self.fail(f"Redpanda returned {got!r}")
        self.ok("Redpanda produce and consume on the advertised broker address")
        self.jupyter_token()
        clients = (
            "import json, os, duckdb, trino, urllib.parse, urllib.request\nfrom pyspark.sql import SparkSession\nenv = os.environ\n"  # noqa: E501
            "duckdb.connect().execute('LOAD httpfs; LOAD iceberg; LOAD avro')\n"
            "if env.get('TRINO_AUTH', 'none') == 'oauth2':\n"
            "    form = {'grant_type': 'client_credentials', 'client_id': 'svc-notebooks',"
            " 'client_secret': env['KEYCLOAK_SVC_NOTEBOOKS_SECRET']}\n"
            "    r = urllib.request.urlopen(urllib.request.Request(env['KEYCLOAK_TOKEN_URL'],"
            " data=urllib.parse.urlencode(form).encode()), timeout=20)\n"
            "    conn = trino.dbapi.connect(host=env['TRINO_HOST'], port=int(env['TRINO_TLS_PORT']),"
            " user='service-account-svc-notebooks', http_scheme='https',"
            " auth=trino.auth.JWTAuthentication(json.load(r)['access_token']), verify=env['TRINO_CA'])\n"
            "else:\n"
            "    conn = trino.dbapi.connect(host=env['TRINO_HOST'], port=int(env['TRINO_PORT']), user='smoke')\n"
            "c = conn.cursor()\n"
            "c.execute('SELECT 1'); assert c.fetchone()[0] == 1\n"
            "assert SparkSession.builder.getOrCreate().sql('SELECT 1').first()[0] == 1\n"
        )  # noqa: E501
        self.sh("etl", "deploy/jupyterlab", clients, python=True)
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
