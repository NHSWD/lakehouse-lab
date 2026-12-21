#!/bin/sh
# Idempotently create the `rag` role and database with the pgvector extension in the core Postgres (ADR-0008 s5).
# postgres/init.sh only runs on a fresh data volume, so this is the SQL source of the pre-install Job (scripts/k8s.py copies it into the ConfigMap db-bootstrap) for the `ai` profile and an existing volume
# works without `make reset`. CREATE EXTENSION needs a superuser, so it runs here and not in the least-privilege rag-index
# one-shot (deviation from ADR-0008 s5, which names rag-index). The password reaches psql through the container environment.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
set -a; . "$COMPOSE_ENV_FILES"; set +a
: "${RAG_DB_PASSWORD:?run make env}"
dc() { docker compose -f "$ROOT/deploy/compose/docker-compose.yml" --profile core "$@"; }
dc exec -T -e RAG_DB_PASSWORD postgres \
  sh -c 'psql -v ON_ERROR_STOP=1 --quiet --username "${POSTGRES_USER:-postgres}" --dbname postgres' <<'SQL'
\getenv rag_pw RAG_DB_PASSWORD
SELECT 'CREATE ROLE rag LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag') \gexec
SELECT format('ALTER ROLE rag PASSWORD %L', :'rag_pw') \gexec
SELECT 'CREATE DATABASE rag OWNER rag' WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'rag') \gexec
SQL
dc exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 --quiet --username "${POSTGRES_USER:-postgres}" --dbname rag' <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;
ALTER EXTENSION vector UPDATE;
SQL
echo "ai database ready (rag role and database, vector extension)"
