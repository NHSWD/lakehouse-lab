#!/bin/sh
# Smoke test for the `etl` profile. Needs the stack up (`make up PROFILES=etl`). Exit 0 = pass.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/deploy/compose/docker-compose.yml"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
dc() { docker compose -f "$F" --profile core --profile etl "$@"; }
fail() { echo "FAIL: $*" >&2; dc ps -a >&2 || true; exit 1; }

for s in spark dagster-daemon dagster-webserver; do
  st="$(dc ps --format '{{.Health}}' "$s")"
  [ "$st" = healthy ] || fail "$s is not healthy ($st)"
  echo "ok: $s healthy"
done

# the published UIs, from the host
spark_ui="$(dc port spark 4040)" || fail "Spark UI port is not published"
dagster="$(dc port dagster-webserver 3000)" || fail "Dagster port is not published"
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
    "silver/orders": ["bronze_orders"],
    "gold/daily_revenue": ["silver/orders"],
    "gold/orders_by_status": ["silver/orders"],
}
sys.exit(None if got == want else f"asset graph differs: {got}")
' || fail "Dagster asset graph"
echo "ok: asset graph generate -> bronze -> silver -> gold is loaded"

dc exec -T dagster-daemon dbt --version >/dev/null || fail "dbt is not runnable in the code location"
echo "ok: dbt runs in the code-location container"
dc exec -T dagster-daemon python - < "$ROOT/deploy/compose/dagster/smoke_etl.py" || fail "data path"
echo "etl smoke passed"
