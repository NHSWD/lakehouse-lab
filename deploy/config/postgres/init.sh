#!/bin/sh
# Runs once on first init of the data volume (ADR-0003 s2). Passwords come from the container environment, which the chart
# fills from .env; psql reads them from the environment (`\getenv`), never from its arguments or a file.
set -eu
: "${POLARIS_DB_PASSWORD:?}" "${DAGSTER_DB_PASSWORD:?}"
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<'SQL'
\getenv polaris_pw POLARIS_DB_PASSWORD
\getenv dagster_pw DAGSTER_DB_PASSWORD
CREATE ROLE polaris LOGIN PASSWORD :'polaris_pw';
CREATE ROLE dagster LOGIN PASSWORD :'dagster_pw';
CREATE DATABASE polaris OWNER polaris;
CREATE DATABASE dagster OWNER dagster;
\connect polaris
CREATE SCHEMA polaris_schema AUTHORIZATION polaris;
GRANT USAGE, CREATE ON SCHEMA polaris_schema TO polaris;
SQL
