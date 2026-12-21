#!/bin/sh
# Runs once on first init of the data volume (ADR-0003 s2). Passwords come from the container environment, which the chart
# fills from .env; they are passed as psql variables, never written to a file.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v polaris_pw="$POLARIS_DB_PASSWORD" -v dagster_pw="$DAGSTER_DB_PASSWORD" <<'SQL'
CREATE ROLE polaris LOGIN PASSWORD :'polaris_pw';
CREATE ROLE dagster LOGIN PASSWORD :'dagster_pw';
CREATE DATABASE polaris OWNER polaris;
CREATE DATABASE dagster OWNER dagster;
\connect polaris
CREATE SCHEMA polaris_schema AUTHORIZATION polaris;
GRANT USAGE, CREATE ON SCHEMA polaris_schema TO polaris;
SQL
