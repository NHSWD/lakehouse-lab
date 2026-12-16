# governance/

Identity and access policy of the `governance` profile (issue #146, ADR-0006).

- `rules.py` generates `deploy/compose/trino/rules.json` (`python3 -m governance.rules`); a test fails when it is stale.
- `apply_realm.py` re-applies `deploy/compose/keycloak/realm.json` to a running Keycloak (partial import, no drop).
- `check_personas.py` logs in as each persona and proves the grants, masks, filter and impersonation against Trino.

## Credentials
Each persona has its own generated password (`KEYCLOAK_PERSONA_PASSWORD_<PERSONA>` in `.env`, made by `make env`); nothing is
shared and nothing is hard-coded. Tokens carry `aud=trino` through an audience mapper, so Trino needs no extra accepted audience.

`make reset CONFIRM=yes` removes the `.env` of the checkout it runs from and fails if that checkout has none. Run it from a checkout
or worktree that has the `.env` the stack was started with.

## Known limit: the region filter covers only the customer tables
The `regional_analyst` sees only the customers whose address ends in one of four cities (`REGION_CITIES` in `rules.py`).
The data has **no country or region column**, only the free-text address, so a row filter exists on `silver.customers` and
`gold.dim_customer` only. Orders, order items, products, `daily_revenue` and the other gold tables have no column to filter on and
are readable in full by the regional analyst (PII masks still apply to the customer tables). A real region needs a region column
added upstream (source data, dbt models) first; `tests/unit/test_governance_rules.py` pins the covered tables, so widening the
filter is a deliberate change.

## Metadata ingestion and lineage (issue #147, ADR-0006 s4, s5)
`make metadata-ingest` (needs `make up PROFILES=etl,governance` and a pipeline run) copies the dbt manifest out of the Dagster
container and runs the one-shot `openmetadata-ingestion` container (`ingest.py`, scale 0 so `make up` never starts it):
- Trino (as `svc-e2e`, HTTPS, verified certificate): tables and columns of bronze, silver and gold.
- dbt: descriptions, tests, the source -> silver -> gold lineage and the `pii` tags (classification `dbtTags`). The tags come from
  `tags: [pii]` beside `meta: {pii: true}` in the dbt files; a unit test keeps the two lists equal.
- Dagster: pipelines and tasks (the connector gives no table edges).
- Landing: the landing bucket, shop API and Redpanda topic as `landing.*` containers with edges into the bronze tables. No tool
  reports these (Spark and dlt emit no lineage; Spark OpenLineage is out of scope), so `ingest.py` writes them, mirroring `LANDING`.
Result: landing -> bronze -> silver -> gold in the OpenMetadata UI (port 8585). `python -m governance.ingest --verify` (run through
`smoke-governance`) checks the PII tags and the upstream of `gold.fct_order_items`.
The ingestion signs in as the OpenMetadata admin with the generated `OPENMETADATA_ADMIN_PASSWORD`. OpenMetadata has no setting
for the initial password, so on a fresh server the first run rotates the product's initial one (`INITIAL_ADMIN_PASSWORD`, used
only for that) to the generated one. The UI is on loopback only; its own basic auth is the documented M3 gap.
