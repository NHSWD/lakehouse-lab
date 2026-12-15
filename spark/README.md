# `spark/`

`bronze.py` is one loader for every batch source (`orders`, `order_items` from CSV; `customers`, `products` from the dlt Parquet files): it loads the landing files named in the
source's manifest into Iceberg `bronze.<source>` (catalog `POLARIS_CATALOG`). A source is its columns plus its manifest key
(`SOURCES`). It is a Spark Connect client: the driver and all Iceberg work run in the `spark` container.

| Column | Type | Content |
|---|---|---|
| the source columns (orders: `order_id`, `customer_id`, `order_ts`, `status`, `amount`) | string | raw source values; an empty CSV field is null; Parquet values are cast to string, timestamps in UTC; dlt's `_dlt_*` columns are dropped |
| `_source_file` | string | `s3a://` URI of the landing file (partition column) |
| `_ingested_at` | timestamp | when the load ran |

Duplicates and invalid rows are kept; cleaning is silver's job (dbt).

## Run by hand
The Dagster asset `bronze_orders` runs this job (`orchestration/README.md`). To run only this step, with the stack up
(`make up PROFILES=etl`), from the repo root:

```sh
# 1. generate the landing files from the host (credentials and bucket from .env; S3 is published on 127.0.0.1:8333)
(set -a; . ./.env; set +a; S3_ENDPOINT=http://127.0.0.1:8333 uv run python -m ingestion)
# 2. load them into bronze, in the code-location container (Spark Connect client and environment)
COMPOSE_ENV_FILES="$PWD/.env" docker compose -f deploy/compose/docker-compose.yml --profile core --profile etl \
  exec -T -w /opt/dagster/code dagster-daemon python -m spark.bronze orders
```

The job fails if a file's row count differs from the manifest, before writing (landing) and after (bronze), and before
writing if bronze holds a `_source_file` the manifest no longer lists. Bronze rows therefore always equal landed rows.

## Re-runs
The write replaces the partitions of the files it reads, so running it again does not duplicate rows. Landing is immutable
and manifests only grow. If a file disappears from the manifest while bronze still holds its rows, the load fails
(`bronze holds N file(s) missing from the landing manifest`) and writes nothing; restore the manifest, or reset
(`ingestion/README.md`) and load again.
