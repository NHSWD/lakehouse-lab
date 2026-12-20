#!/bin/sh
# Smoke test for the `etl` profile. Needs the stack up (`make compose-up PROFILES=etl`). Exit 0 = pass.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/deploy/compose/docker-compose.yml"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
export TRINO_AUTH="${TRINO_AUTH:-none}" # compose requires it; only `make compose-up` picks the mode (exec/ps never recreate)
dc() { docker compose -f "$F" --profile core --profile etl "$@"; }
fail() { echo "FAIL: $*" >&2; dc ps -a >&2 || true; exit 1; }

set -a; . "$COMPOSE_ENV_FILES"; set +a # CPORT_* for the published-port lookups
for s in spark dagster-daemon dagster-webserver shop-api redpanda jupyterlab; do
  st="$(dc ps --format '{{.Health}}' "$s")"
  [ "$st" = healthy ] || fail "$s is not healthy ($st)"
  echo "ok: $s healthy"
done

# the published UIs, from the host
spark_ui="$(dc port spark "${CPORT_SPARK_UI:?}")" || fail "Spark UI port is not published"
dagster="$(dc port dagster-webserver "${CPORT_DAGSTER:?}")" || fail "Dagster port is not published"
curl -sf -o /dev/null "http://$spark_ui/api/v1/applications" || fail "Spark UI on $spark_ui"
echo "ok: Spark UI answers on $spark_ui"
q='{"query":"{ workspaceOrError { ... on Workspace { locationEntries { name loadStatus locationOrLoadError { __typename } } } } }"}'
res="$(curl -sf -H 'Content-Type: application/json' -d "$q" "http://$dagster/graphql")" || fail "Dagster UI on $dagster"
case "$res" in
  *'"__typename":"RepositoryLocation"'*) echo "ok: Dagster ($dagster) loaded the code location" ;;
  *) fail "Dagster code location not loaded: $res" ;;
esac

# the asset graph, with lineage from generate to gold
q='{"query":"{ assetNodes { assetKey { path } dependencyKeys { path } } }"}'
res="$(curl -sf -H 'Content-Type: application/json' -d "$q" "http://$dagster/graphql")" || fail "Dagster asset query"
printf '%s' "$res" | python3 -I -c '
import json, sys
nodes = json.load(sys.stdin)["data"]["assetNodes"]
got = {"/".join(n["assetKey"]["path"]): sorted("/".join(d["path"]) for d in n["dependencyKeys"]) for n in nodes}
want = {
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
# only the generate -> bronze -> silver -> gold chain is pinned; extra assets (e.g. iceberg_maintenance) are allowed
bad = {k: got.get(k) for k, v in want.items() if got.get(k) != v}
sys.exit(None if not bad else f"asset graph differs (key: got): {bad}")
' || fail "Dagster asset graph"
echo "ok: asset graph generate -> bronze -> silver -> gold is loaded"

dc exec -T dagster-daemon dbt --version >/dev/null || fail "dbt is not runnable in the code location"
echo "ok: dbt runs in the code-location container"
dc exec -T dagster-daemon python - < "$ROOT/deploy/config/dagster/smoke_etl.py" || fail "data path"

# shop API: no host port, so call it from the code location the way ingestion will (it answers 429 now and then)
dc exec -T dagster-daemon python - <<'EOF' || fail "shop API"
import json, os, sys, time, urllib.error, urllib.request

base = os.environ["SHOP_API_URL"]

for entity, want in (("customers", 2020), ("products", 505)):
    for attempt in range(3):
        try:
            res = urllib.request.urlopen(f"{base}/{entity}?page_size=1", timeout=10)
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            time.sleep(int(e.headers.get("Retry-After", "1")))
    total = json.load(res)["total"]
    if total != want:
        sys.exit(f"{entity}: total {total}, expected {want}")
    print(f"ok: shop API /{entity} serves {total} records")
EOF

# Redpanda: a round trip through the advertised in-network address, on a scratch topic
rpk() { dc exec -T redpanda bash -c 'exec rpk -X brokers="$KAFKA_BROKERS" "$@"' rpk "$@"; }
topic="smoke_$$"
rpk topic create "$topic" -p 3 >/dev/null || fail "Redpanda topic create"
printf 'ping\n' | rpk topic produce "$topic" >/dev/null || fail "Redpanda produce"
got="$(rpk topic consume "$topic" -n 1 -o start -f '%v')" || fail "Redpanda consume"
rpk topic delete "$topic" >/dev/null || fail "Redpanda topic delete"
[ "$got" = ping ] || fail "Redpanda returned '$got'"
echo "ok: Redpanda produce and consume on the advertised broker address"

# JupyterLab from the host: refused without the token or with a wrong one, served with it
jupyter="$(dc port jupyterlab "${CPORT_JUPYTERLAB:?}")" || fail "JupyterLab port is not published"
status() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
for path in api/status api/contents api/kernels; do
  code="$(status "http://$jupyter/$path")"
  [ "$code" = 403 ] || fail "JupyterLab /$path without the token: HTTP $code"
done
code="$(status -H 'Authorization: token wrong' "http://$jupyter/api/contents")"
[ "$code" = 403 ] || fail "JupyterLab with a wrong token: HTTP $code"
code="$(status "http://$jupyter/lab")"
[ "$code" = 302 ] || fail "JupyterLab /lab without the token: HTTP $code (want a redirect to the login page)"
echo "ok: JupyterLab refuses requests without the token"
# the header goes through stdin, so the token never shows in a process list or in the output
code="$(dc exec -T jupyterlab sh -c 'printf "Authorization: token %s" "$JUPYTER_TOKEN"' | status -H @- "http://$jupyter/api/contents")"
[ "$code" = 200 ] || fail "JupyterLab with the token: HTTP $code"
echo "ok: JupyterLab serves requests with the token on $jupyter"

# the notebook clients, with the extensions installed at build time
dc exec -T jupyterlab python - <<'EOF' || fail "notebook clients"
import json
import os
import urllib.parse
import urllib.request

import duckdb
import trino
from pyspark.sql import SparkSession

env = os.environ
duckdb.connect().execute("LOAD httpfs; LOAD iceberg; LOAD avro")
if env.get("TRINO_AUTH", "none") == "oauth2":  # governance is up: the notebooks service account over HTTPS
    form = {"grant_type": "client_credentials", "client_id": "svc-notebooks", "client_secret": env["KEYCLOAK_SVC_NOTEBOOKS_SECRET"]}
    with urllib.request.urlopen(urllib.request.Request(env["KEYCLOAK_TOKEN_URL"], data=urllib.parse.urlencode(form).encode())) as r:
        jwt = json.load(r)["access_token"]
    conn = trino.dbapi.connect(host=env["TRINO_HOST"], port=int(env["TRINO_TLS_PORT"]), user="service-account-svc-notebooks",
        http_scheme="https", auth=trino.auth.JWTAuthentication(jwt), verify=env["TRINO_CA"])
else:
    conn = trino.dbapi.connect(host=env["TRINO_HOST"], port=int(env["TRINO_PORT"]), user="smoke")
cur = conn.cursor()
cur.execute("SELECT 1")
assert cur.fetchone()[0] == 1
assert SparkSession.builder.getOrCreate().sql("SELECT 1").first()[0] == 1
print("ok: DuckDB extensions, Trino and Spark Connect work in JupyterLab")
EOF
echo "etl smoke passed"
