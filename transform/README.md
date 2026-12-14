# `transform/`

dbt project (dbt-trino) that builds silver and gold from `bronze.orders` in catalog `POLARIS_CATALOG` (ADR-0003 s6).

| Table | Grain | Content |
|---|---|---|
| `silver.orders` | one per `order_id` | typed rows that satisfy the landing contract, deduplicated |
| `gold.daily_revenue` | one per UTC day | `order_count`, `total_amount` (all statuses), `revenue` (without cancelled) |
| `gold.orders_by_status` | one per status | `order_count`, `total_amount` |

A row is rejected if `order_id` or `customer_id` is empty, `order_ts` is not exactly `YYYY-MM-DDTHH:MM:SSZ` (a real UTC date and time), `status` is not one of
`order_statuses` (`dbt_project.yml`), or `amount` is not a positive number. Of rows sharing an `order_id`, the latest load
wins.

Environment (all required): `TRINO_HOST`, `TRINO_PORT`, `POLARIS_CATALOG`.

## Run by hand
The Dagster dbt assets run this project (`orchestration/README.md`). To run only dbt, with the stack up and a loaded
`bronze.orders`, from the repo root:

```sh
COMPOSE_ENV_FILES="$PWD/.env" docker compose -f deploy/compose/docker-compose.yml --profile core --profile etl \
  exec -T -w /opt/dagster/code/transform dagster-daemon dbt build --profiles-dir .
```

The project is baked into the image; run `make up PROFILES=etl` again after changing it.

## Reconciliation and its limit (M1)
For a clean load, `silver.orders` rows = `rows_written - duplicates_injected - invalid_injected` of the landing manifest.
Silver is derived from bronze only and does not read the manifest: landing is treated as append-only in M1. Bronze keeps the
rows of a file that is later dropped from the manifest (for example after regenerating with fewer `--days`), so silver keeps
them too and no longer matches the manifest. Handling that is out of scope for M1; to start clean, drop `bronze.orders`,
reload it and rebuild.

The dbt tests check silver's own rules (including a unit test of the `order_ts` format) and that both gold tables add up to
silver. They cannot see the manifest.
