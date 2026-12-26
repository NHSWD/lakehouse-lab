# governance/

Identity and access policy of the `governance` profile (issue #146, ADR-0006).

- `rules.py` generates `deploy/config/trino/rules.json` (`python3 -m governance.rules`); a test fails when it is stale.
- `apply_realm.py` re-applies `deploy/config/keycloak/realm.json` to a running Keycloak (partial import, no drop).
- `check_personas.py` logs in as each persona and proves the grants, masks, filter and impersonation against Trino.

## Credentials
Each persona has its own generated password (`KEYCLOAK_PERSONA_PASSWORD_<PERSONA>` in `.env`, made by `make env`); nothing is
shared and nothing is hard-coded. Tokens carry `aud=trino` through an audience mapper, so Trino needs no extra accepted audience.

`make reset CONFIRM=yes` removes the `.env` of the checkout it runs from and fails if that checkout has none. Run it from a checkout
or worktree that has the `.env` the stack was started with.

## Region filter on the customer tables and the gold facts
The `regional_analyst` sees only the customers whose address ends in one of four cities (`REGION_CITIES` in `rules.py`).
`silver.customers` and `gold.dim_customer` filter on `address`. `gold.fct_order_items` and `gold.fct_page_views` carry the
non-PII column `customer_country` (the same city, from the dbt macro `customer_versions`) and are filtered on it, because a row
filter on the dimension does not limit the facts (ADR-0007 s3). Anonymous page views have no country and are hidden from the
regional analyst. Other gold tables (`daily_revenue`, `orders_by_status`, ...) have no customer column and stay readable in full.
A unit test keeps both filters, the dbt var `region_cities` and the column in sync.

## Audit log (issue #149, ADR-0006 s7)
Every completed Trino query and every Keycloak login lands in `<catalog>.audit.events` (`governance/audit_writer.py`, the
`audit-writer` container). Only `auditor` reads it (`rules.py`); the engineer is denied too, and only
`service-account-svc-audit-writer` writes. Columns that matter: `principal` is the authenticated caller, `user_name` the
effective persona, `agent_account` is set when they differ (`ai-agent` running as `analyst`: principal `ai-agent`, user
`analyst`, agent_account `ai-agent`); `masked` and `filtered` say whether a mask or row filter applied; `tables` is JSON with the
columns read and the expressions; `state` is `FINISHED`/`FAILED` for a query and the Keycloak event type for a login
(`LOGIN`, `LOGIN_ERROR`, `LOGOUT`, `CLIENT_LOGIN`, `CLIENT_LOGIN_ERROR`; `principal` is the username).
`python3 governance/check_audit.py` proves it end to end (also run by `make smoke PROFILES=etl,governance`).
Decisions the ADR left to G3:
- **Keycloak route:** the admin events API, polled every 5 s with the writer's own client (no extra container or SPI). Keycloak 26.8 needs
  the `kc-admin-api` client scope on a service account that calls the admin API; without it the call is a 401.
- **Dead receiver:** tested, a stopped writer does not fail or slow a query (Trino only logs the failed post), so the Kafka fallback is not needed.
  The events during the outage are lost; a Trino outage is covered by retrying the insert.
- **Maintenance (issue #405):** each insert is a snapshot and a metadata file, and Polaris holds the current metadata in heap.
  At start and then hourly the writer runs `expire_snapshots` (older than 1 h) and `remove_orphan_files` (older than 7 days,
  Trino's minimum; no dry run) on this table, and the table deletes all but its last 10 old metadata files on commit. Rows are
  never touched; time travel reaches back one hour only. Metadata files written before this are removed as orphans.
- **Not audited:** the writer's own statements (they would audit themselves) and its own Keycloak logins. Spark and DuckDB reads (known limit).
- **Trust:** the receiver checks a bearer secret (`AUDIT_INGEST_TOKEN`), the port is not published.

## Metadata ingestion and lineage (issue #147, ADR-0006 s4, s5)
`make metadata-ingest` (needs `make up PROFILES=etl,governance` and a pipeline run) copies the dbt manifest out of the Dagster
pod and runs the `openmetadata-ingestion` Job (`ingest.py`; disabled in the governance chart so `make up` never starts it):
- Trino (as `svc-e2e`, HTTPS, verified certificate): tables and columns of bronze, silver and gold.
- dbt: descriptions, tests, the source -> silver -> gold lineage and the `pii` tags (classification `dbtTags`). The tags come from
  `tags: [pii]` beside `meta: {pii: true}` in the dbt files; a unit test keeps the two lists equal.
- Dagster: pipelines and tasks (the connector gives no table edges).
- Landing: the landing bucket, shop API and Redpanda topic as `landing.*` containers with edges into the bronze tables. No tool
  reports these (Spark and dlt emit no lineage; Spark OpenLineage is out of scope), so `ingest.py` writes them, mirroring `LANDING`.
Result: landing -> bronze -> silver -> gold in the OpenMetadata UI (port 8585). `python -m governance.ingest --verify` (run by
`make smoke` once the ingestion ran) checks the PII tags and the upstream of `gold.fct_order_items`.
OpenMetadata signs in through Keycloak only (issue #260, ADR-0006 amendment): a persona uses the UI with its realm password, and
nobody has a password login. The ingestion gets the token of the service account `svc-om-ingest` (the only OpenMetadata admin,
`KEYCLOAK_SVC_OM_INGEST_SECRET`), reads the `ingestion-bot` token with it and runs as that bot. OpenMetadata signs that token with
a key pair made once per cluster (Secret `openmetadata-jwt-keys`, issue #303); a bot token the key does not match is replaced.
`make up` also takes admin rights away from the built-in `admin` account of older setups (issue #304).

OpenMetadata encrypts the credentials it stores with `OPENMETADATA_FERNET_KEY`, generated into `.env` for each install, not the
public default of the chart (issue #325). A database written under another key cannot be read with this one and is not
re-encrypted: an older install is recreated by hand ("Upgrading an install made before #325" in `docs/runbooks/m3.md`).

## BI identities (issue #180, ADR-0007 s2, s4, s5, s6)
- **Realm** (`deploy/config/keycloak/realm.json`): clients `superset` and `grafana` (login, standard flow, secrets generated), `svc-cube`
  (client credentials, 15 min tokens, `aud=trino`), persona `business_user`, and realm app roles `superset-alpha|sqllab|gamma|audit`,
  `grafana-admin|viewer`. A "User Realm Role" mapper puts them in the `groups` claim (Superset) and the `roles` claim (Grafana).
  `svc-superset` is not created (ADR-0007 s2; the audit dashboard uses the signed-in user's own token, s5a).
- **Role mapping:** data_engineer -> Superset Builder and SQL Lab, Grafana admin; analyst, regional_analyst, data_scientist -> Superset Builder, Grafana Viewer;
  business_user -> Superset Gamma only; auditor -> Grafana Viewer and Superset Audit. The only Superset Admin is the local `admin`. Superset (`superset_config.py`, `AUTH_ROLES_MAPPING`) and
  Grafana (`GF_AUTH_GENERIC_OAUTH_*`, strict role path) refuse a user with no mapped role. `make up` always installs `governance`, so
  SSO is always on; the local Superset admin and the Grafana admin can log in too.
- **Cube -> Trino:** `deploy/config/cube/cube.js` `driverFactory` opens the connection as `svc-cube` (Bearer, refreshed a minute before
  expiry) with the Trino user set to the persona. `rules.json` lets `service-account-svc-cube` impersonate only `BI_PERSONAS` (not the auditor,
  not `ai-agent`) and gives it no grants. `business_user` has gold SELECT with PII masked like `analyst`.
- **Direct Trino access (ADR-0007 s4, decided):** Trino ignores a missing `aud` claim, so a Keycloak client role cannot deny it (tried, then
  dropped). Instead `http-server.authentication.oauth2.user-mapping.pattern=(?!business_user$)(.*)` refuses that *principal*; svc-cube acting as
  business_user is another principal. Checked against Trino 484: direct login 401, via svc-cube allowed.
- **Pipeline exporter:** `svc-exporter` (client credentials) is read-only and has `SELECT` on `$snapshots` and `$files` of
  bronze, silver and gold only, without the `$files` columns that carry data values. No base table, no listing, no write.
- **Audit:** nothing new to store. The existing columns hold both identities: `principal` = `service-account-svc-cube`, `user_name` = the
  persona, `agent_account` = `service-account-svc-cube`. `check_audit.py` and `check_personas.py` prove it when `KEYCLOAK_SVC_CUBE_SECRET` is set.
- **Residual risk:** svc-cube can act as `data_engineer` (the SQL Lab persona of ADR-0007 s2), so its secret is as sensitive as an engineer login.
- **OpenMetadata:** `make metadata-ingest` also ingests Superset (API, local `svc-om` user with role Alpha, `lineageInformation.dbServicePrefixes`
  = the Trino service) when the `bi` profile is up; `--verify` then requires each dashboard to trace to a gold table (skipped until D12 adds dashboards).
