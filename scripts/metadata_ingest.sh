#!/bin/sh
# Run the OpenMetadata ingestion (governance/ingest.py, issue #147). Needs `make compose-up PROFILES=etl,governance`; the Trino tables
# and the dbt manifest exist after the pipeline ran (`make demo-m2`). Copies the manifest the Dagster code location parsed
# to build/metadata/manifest.json (the ingestion container reads it from there), then runs the one-shot container.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/deploy/compose/docker-compose.yml"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
export TRINO_AUTH="${TRINO_AUTH:-oauth2}" # compose requires it; the ingestion reads Trino through the governance login only
dc() { docker compose -f "$F" --profile core --profile etl --profile governance "$@"; }
set -a; . "$COMPOSE_ENV_FILES"; set +a
mkdir -p "$ROOT/build/metadata"
dc cp dagster-daemon:/opt/dagster/code/transform/target/manifest.json "$ROOT/build/metadata/manifest.json"
dc build openmetadata-ingestion
dc run --rm --no-deps openmetadata-ingestion
