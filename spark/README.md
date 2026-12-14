# `spark/`

`bronze_orders.py` loads the landing orders files named in the landing manifest into Iceberg `bronze.orders`
(catalog `POLARIS_CATALOG`). It is a Spark Connect client: the driver and all Iceberg work run in the `spark` container.

| Column | Type | Content |
|---|---|---|
| `order_id`, `customer_id`, `order_ts`, `status`, `amount` | string | raw source values; an empty CSV field is null |
| `_source_file` | string | `s3a://` URI of the landing file (partition column) |
| `_ingested_at` | timestamp | when the load ran |

Duplicates and invalid rows are kept; cleaning is silver's job (dbt).

## Run by hand
Needs `make up PROFILES=etl`, run from the repo root. Until the Dagster asset graph (#39) triggers it, pipe the job into the
code-location container, which has the Spark Connect client and the environment:

```sh
# 1. generate the landing files from the host (credentials from .env; S3 is published on 127.0.0.1:8333)
(set -a; . ./.env; set +a; S3_ENDPOINT=http://127.0.0.1:8333 uv run python -m ingestion)
# 2. load them into bronze
COMPOSE_ENV_FILES="$PWD/.env" docker compose -f deploy/compose/docker-compose.yml --profile core --profile etl \
  exec -T dagster-daemon python - < spark/bronze_orders.py
```

The job fails if a file's row count differs from the manifest, before writing (landing) and after (bronze).

## Re-runs
The write replaces the partitions of the files it reads, so running it again does not duplicate rows. A landing file that
is no longer in the manifest (for example after generating with fewer `--days`) keeps its rows in bronze; `table_rows` then
exceeds `landing_rows`. To start clean, drop `bronze.orders` and run the job again.
