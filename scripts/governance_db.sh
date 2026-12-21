#!/bin/sh
# Idempotently create the Keycloak and OpenMetadata roles and databases in the core Postgres (ADR-0006 s1, s4).
# postgres/init.sh only runs on a fresh data volume, so this is the SQL source of the pre-install Job (scripts/k8s.py copies it into the ConfigMap db-bootstrap) for the `governance` profile and an existing
# volume works without `make reset`. Runs inside the postgres pod, with the passwords in its environment (the Job does). Passwords reach psql through the container
# environment (`\getenv`), never on a command line or in a file; an existing role gets the current .env password.
set -eu
: "${KEYCLOAK_DB_PASSWORD:?set}" "${OPENMETADATA_DB_PASSWORD:?set}"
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
# Setups from before the Keycloak sign-in (#260) keep OpenMetadata's built-in `admin` account, still an admin: a realm user
# of that name would sign in as it (#304). The only OpenMetadata admin is the service account of svc-om-ingest.
sh -c 'psql -v ON_ERROR_STOP=1 --quiet --username "${POSTGRES_USER:-postgres}" --dbname openmetadata_db' <<'SQL'
SELECT $q$UPDATE user_entity SET json = jsonb_set(json, '{isAdmin}', 'false') WHERE name = 'admin' AND json ->> 'isAdmin' = 'true'$q$
WHERE to_regclass('user_entity') IS NOT NULL \gexec
SQL
echo "governance databases ready (keycloak, openmetadata_db)"
