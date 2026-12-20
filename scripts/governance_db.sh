#!/bin/sh
# Idempotently create the Keycloak and OpenMetadata roles and databases in the core Postgres (ADR-0006 s1, s4).
# postgres/init.sh only runs on a fresh data volume, so this is the SQL source of the pre-install Job (scripts/k8s.py copies it into the ConfigMap db-bootstrap) for the `governance` profile and an existing
# volume works without `make reset`. Needs the postgres container running. Passwords reach psql through the container
# environment (`\getenv`), never on a command line or in a file; an existing role gets the current .env password.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
set -a; . "$COMPOSE_ENV_FILES"; set +a
: "${KEYCLOAK_DB_PASSWORD:?run make env}" "${OPENMETADATA_DB_PASSWORD:?run make env}"
docker compose -f "$ROOT/deploy/compose/docker-compose.yml" --profile core exec -T \
  -e KEYCLOAK_DB_PASSWORD -e OPENMETADATA_DB_PASSWORD postgres \
  sh -c 'psql -v ON_ERROR_STOP=1 --quiet --username "${POSTGRES_USER:-postgres}" --dbname postgres' <<'SQL'
\getenv kc_pw KEYCLOAK_DB_PASSWORD
\getenv om_pw OPENMETADATA_DB_PASSWORD
SELECT 'CREATE ROLE keycloak LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'keycloak') \gexec
SELECT 'CREATE ROLE openmetadata LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'openmetadata') \gexec
SELECT format('ALTER ROLE keycloak PASSWORD %L', :'kc_pw') \gexec
SELECT format('ALTER ROLE openmetadata PASSWORD %L', :'om_pw') \gexec
SELECT 'CREATE DATABASE keycloak OWNER keycloak' WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'keycloak') \gexec
SELECT 'CREATE DATABASE openmetadata_db OWNER openmetadata' WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'openmetadata_db') \gexec
SQL
echo "governance databases ready (keycloak, openmetadata_db)"
