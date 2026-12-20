"""Smoke checks of the etl profile."""

from __future__ import annotations

import os

from ..common import ns
from .base import SmokeBase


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
        self.sh("etl", "deploy/spark", "curl -sf http://localhost:4040/api/v1/applications >/dev/null")
        self.ok("Spark UI answers")
        graphql = (
            "import json, urllib.request as u\n"
            "q = {'query': '{ workspaceOrError { ... on Workspace { locationEntries { name '\n"
            "'locationOrLoadError { __typename } } } } }'}\n"
            "h = {'Content-Type': 'application/json'}\n"
            "r = u.urlopen(u.Request('http://dagster-webserver:3000/graphql', json.dumps(q).encode(), h), timeout=20)\n"
            "body = r.read().decode()\nassert 'RepositoryLocation' in body, body\nprint('loaded')\n"
        )
        self.sh("etl", "deploy/dagster-daemon", graphql, python=True)
        self.ok("Dagster loaded the code location")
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
        jup = (
            "import os, urllib.error, urllib.request as u\n"
            "def code(path, tok=None):\n    h = {'Authorization': 'token ' + tok} if tok else {}\n"
            "    try:\n        req = u.Request('http://localhost:8888/' + path, headers=h)\n"
            "        return u.urlopen(req, timeout=10).status\n"
            "    except urllib.error.HTTPError as e:\n        return e.code\n"
            "assert code('api/contents') == 403\nassert code('api/contents', 'wrong') == 403\n"
            "assert code('api/contents', os.environ['JUPYTER_TOKEN']) == 200\n"
        )
        self.sh("etl", "deploy/jupyterlab", jup, python=True)
        self.ok("JupyterLab refuses requests without the token and serves them with it")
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
