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
curl -sf -o /dev/null http://127.0.0.1:4040/api/v1/applications || fail "Spark UI on 4040"
echo "ok: Spark UI answers on 127.0.0.1:4040"
q='{"query":"{ workspaceOrError { ... on Workspace { locationEntries { name loadStatus locationOrLoadError { __typename } } } } }"}'
res="$(curl -sf -H 'Content-Type: application/json' -d "$q" http://127.0.0.1:3010/graphql)" || fail "Dagster UI on 3010"
case "$res" in
  *'"__typename":"RepositoryLocation"'*) echo "ok: Dagster (127.0.0.1:3010) loaded the code location" ;;
  *) fail "Dagster code location not loaded: $res" ;;
esac

dc exec -T dagster-daemon dbt --version >/dev/null || fail "dbt is not runnable in the code location"
echo "ok: dbt runs in the code-location container"
dc exec -T dagster-daemon python - < "$ROOT/deploy/compose/dagster/smoke_etl.py" || fail "data path"
echo "etl smoke passed"
