# `orchestration/`

Dagster code location with the asset graph (ADR-0003 s6, ADR-0005). Two schedules (`daily_batch` 02:00, `weekly_maintenance` Sunday 04:00, both start stopped; enable them in the UI) and a freshness check on `bronze_clickstream` (26 h, evaluated by `clickstream_freshness_sensor`).

| Asset | Runs | Does |
|---|---|---|
| `generated_orders` | `ingestion/` | adds the synthetic orders and order items to the immutable landing bucket (`ingestion/README.md`) |
| `landing_files` | `ingestion/` | checks the landed files against the manifests |
| `bronze_orders` | `spark/bronze.py` | loads them into Iceberg `bronze.orders` through Spark Connect |
| `bronze_order_items` | `spark/bronze.py` | the same loader, into `bronze.order_items` |
| `dlt_shop_customers`, `dlt_shop_products` | `ingestion/shop_dlt.py` (`dagster-dlt`) | pulls the shop API incrementally into landing as Parquet, `shop/<entity>/dt=YYYY-MM-DD/`, and builds their manifests |
| `bronze_customers`, `bronze_products` | `spark/bronze.py` | the same loader, from the Parquet files, into `bronze.customers` and `bronze.products` |
| `bronze_clickstream` | `spark/clickstream.py` | drains the Redpanda topic `clickstream` into `bronze.clickstream` (Structured Streaming, `availableNow`); pool `iceberg_writes` |
| `silver/*` (5), `gold/*` (the M1 tables, the `dim_`/`fct_` star schema) | `transform/` (`dbt build`, including the `dim_customer` snapshot) | one dbt run for all models; every dbt source `bronze.<t>` maps to its `bronze_<t>` asset; dbt tests appear as asset checks |
| `iceberg_maintenance` | `spark/maintenance.py` | per table: `rewrite_data_files`, `rewrite_manifests`, `expire_snapshots`, `remove_orphan_files` (dry run by default, `prefix_listing`, orphans older than 24 h at least); pool `iceberg_writes`, so it never overlaps the sink. Job `maintenance`; run config `snapshot_max_age_hours`, `retain_last`, `tables`, `orphan_dry_run` |

## Run
`make compose-up PROFILES=etl`, open the Dagster UI at http://127.0.0.1:3010 and choose **Materialize all** (or launch the job
`orders_pipeline`). From the command line:

```sh
COMPOSE_ENV_FILES="$PWD/.env" docker compose -f deploy/compose/docker-compose.yml --profile core --profile etl \
  exec -T dagster-daemon dagster job launch -w /opt/dagster/home/workspace.yaml -j orders_pipeline
```

The job `orders_pipeline` does not include the shop assets; launch `shop_pipeline` for them. Its run config is `day` of
the op `shop` (default 0): the simulated day the shop API serves. Each run asks only for records changed since the last one
(dlt keeps the cursor in the landing bucket, so a new container carries on); running the same day again adds no rows.
A 429 from the API is retried.

The job `clickstream_pipeline` runs only `bronze_clickstream`; produce events first (`ingestion/README.md`). Neither
`orders_pipeline` nor `shop_pipeline` includes it.

The scale knob is run config of `generated_orders` (default 10000, at most 1000000), for example in the UI launchpad:

```yaml
ops:
  generated_orders:
    config:
      orders: 1000000
```

`day` (default 0) lands the simulated days up to that one. Changing `orders`, `seed`, `days` or `start_date` on a loaded
stack needs a reset (`ingestion/README.md`).

The code is baked into the image, so run `make compose-up PROFILES=etl` again after changing `ingestion/`, `orchestration/`,
`spark/` or `transform/`. The graph is checked by `sh scripts/smoke_etl.sh`.

`daily_batch` runs the whole graph except maintenance. Maintenance: launch job `maintenance`; to expire fresh snapshots in a demo set `snapshot_max_age_hours: 0` and `retain_last: 1` under `ops.iceberg_maintenance.config`. Set `orphan_dry_run: false` only after a dry run reported the planted orphan.

## Exporter
`exporter.py` publishes runs, asset checks and Iceberg table statistics for Prometheus (service `dagster-exporter`, profile
`obs`, see `deploy/compose/README.md`). It uses `prometheus_client` and the `trino` client (image in
`deploy/images/dagster-exporter/`) and does not import Dagster. A new dbt model or bronze table must be added to `TABLES`
(a unit test fails otherwise).
