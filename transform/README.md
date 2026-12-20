# `transform/`

dbt project (dbt-trino) that builds silver and gold from the bronze tables in catalog `POLARIS_CATALOG` (ADR-0003 s6, ADR-0005).

| Table | Grain | Content |
|---|---|---|
| `silver.orders` | one per `order_id` | typed rows that satisfy the landing contract, deduplicated |
| `silver.order_items` | one per `order_item_id` | valid items (ids present, `quantity >= 1`, `unit_price > 0`), deduplicated |
| `silver.customers`, `silver.products` | one per key | the latest version (by `updated_at`) of every valid record |
| `silver.clickstream` | one per `event_id` | parsed JSON events, deduplicated (at-least-once bronze) |
| `gold.daily_revenue`, `gold.orders_by_status` | day, status | the M1 tables, unchanged |
| `gold.dim_customer` | one per customer version | SCD2 dbt snapshot of `silver.customers` (`dbt_valid_from`, `dbt_valid_to`, key `dbt_scd_id`); PII columns tagged `meta: {pii: true}` and `tags: [pii]` |
| `gold.dim_product`, `gold.dim_date` | product, day | current attributes; calendar from the first to the last order or event day |
| `gold.fct_order_items` | one per valid item of a valid order | `customer_key` is the `dim_customer` version valid at order time |
| `gold.fct_page_views` | one per `page_view` event | `customer_key` is null for anonymous sessions |

A row is rejected if `order_id` or `customer_id` is empty, `order_ts` is not exactly `YYYY-MM-DDTHH:MM:SSZ` (a real UTC date and time), `status` is not one of
`order_statuses` (`dbt_project.yml`), or `amount` is not a positive number. Of rows sharing a key, the latest load
wins.

**SCD2 needs one `dbt build` per load.** The snapshot records a new version when `silver.customers` shows a later `updated_at`
at the time it runs; an intermediate version that no run saw is lost. Run the build after each simulated day. The first version
of a customer is valid from the beginning of time for the fact join (`customer_versions` macro), so history that precedes the
first `updated_at` still resolves.

Environment (all required): `TRINO_HOST`, `TRINO_PORT`, `POLARIS_CATALOG`.

## Run by hand
The Dagster dbt assets run this project (`orchestration/README.md`). To run only dbt, with the stack up and a loaded
`bronze.orders`, from the repo root:

```sh
COMPOSE_ENV_FILES="$PWD/.env" docker compose -f deploy/compose/docker-compose.yml --profile core --profile etl \
  exec -T -w /opt/dagster/code/transform dagster-daemon dbt build --profiles-dir .
```

The project is baked into the image; run `make compose-up PROFILES=etl` again after changing it.

## Reconciliation and its limit
For a clean load, `silver.orders` rows = `rows_written - duplicates_injected - invalid_injected` of the landing manifest.
Silver is derived from bronze only and does not read the manifest: landing is treated as append-only in M1. Bronze keeps the
rows of a file that is later dropped from the manifest, so silver keeps them too and no longer matches the manifest. The
generator never drops one (`ingestion/README.md`, which also has the reset path).

The dbt tests also cover the star: unique and not_null keys, fact-to-dimension relationships, non-overlapping SCD2 windows and gold row counts against silver. The dbt tests check silver's own rules (including a unit test of the `order_ts` format) and that both gold tables add up to
silver. They cannot see the manifest.
