# governance/

Identity and access policy of the `governance` profile (issue #146, ADR-0006).

- `rules.py` generates `deploy/compose/trino/rules.json` (`python3 -m governance.rules`); a test fails when it is stale.
- `apply_realm.py` re-applies `deploy/compose/keycloak/realm.json` to a running Keycloak (partial import, no drop).
- `check_personas.py` logs in as each persona and proves the grants, masks, filter and impersonation against Trino.

## Credentials
Each persona has its own generated password (`KEYCLOAK_PERSONA_PASSWORD_<PERSONA>` in `.env`, made by `make env`); nothing is
shared and nothing is hard-coded. Tokens carry `aud=trino` through an audience mapper, so Trino needs no extra accepted audience.

## Known limit: the region filter covers only the customer tables
The `regional_analyst` sees only the customers whose address ends in one of four cities (`REGION_CITIES` in `rules.py`).
The data has **no country or region column**, only the free-text address, so a row filter exists on `silver.customers` and
`gold.dim_customer` only. Orders, order items, products, `daily_revenue` and the other gold tables have no column to filter on and
are readable in full by the regional analyst (PII masks still apply to the customer tables). A real region needs a region column
added upstream (source data, dbt models) first; `tests/unit/test_governance_rules.py` pins the covered tables, so widening the
filter is a deliberate change.
