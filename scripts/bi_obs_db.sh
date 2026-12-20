#!/bin/sh
# Idempotently create the Superset role and database and the postgres_exporter role in the core Postgres (ADR-0007 s5, s6).
# postgres/init.sh only runs on a fresh data volume, so this is the SQL source of the pre-install Job (scripts/k8s.py copies it into the ConfigMap db-bootstrap) for the `bi` and `obs` profiles and an existing
# volume works without `make reset`. Passwords reach psql through the container environment (`\getenv`), never on a command
# line or in a file; an existing role gets the current .env password.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
set -a; . "$COMPOSE_ENV_FILES"; set +a
: "${SUPERSET_DB_PASSWORD:?run make env}" "${EXPORTER_DB_PASSWORD:?run make env}"
docker compose -f "$ROOT/deploy/compose/docker-compose.yml" --profile core exec -T \
  -e SUPERSET_DB_PASSWORD -e EXPORTER_DB_PASSWORD postgres \
  sh -c 'psql -v ON_ERROR_STOP=1 --quiet --username "${POSTGRES_USER:-postgres}" --dbname postgres' <<'SQL'
\getenv ss_pw SUPERSET_DB_PASSWORD
\getenv ex_pw EXPORTER_DB_PASSWORD
SELECT 'CREATE ROLE superset LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'superset') \gexec
SELECT 'CREATE ROLE exporter LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'exporter') \gexec
SELECT format('ALTER ROLE superset PASSWORD %L', :'ss_pw') \gexec
SELECT format('ALTER ROLE exporter PASSWORD %L', :'ex_pw') \gexec
GRANT pg_monitor TO exporter;
SELECT 'CREATE DATABASE superset OWNER superset' WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'superset') \gexec
SQL
echo "bi/obs databases ready (superset database, exporter role)"
