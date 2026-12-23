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
(`make up PROFILES=etl`, `make forward PROFILES=etl`), from the repo root:

```sh
# 1. generate the landing files from the host (credentials and bucket from .env; S3 is published on 127.0.0.1:8333)
(set -a; . ./.env; set +a; S3_ENDPOINT=http://127.0.0.1:8333 uv run python -m ingestion)
# 2. load them into bronze, in the code-location container (Spark Connect client and environment)
kubectl --context minikube -n lakehouse-etl exec deploy/dagster-daemon -- \
  sh -c 'cd /opt/dagster/code && python -m spark.bronze orders'
```

The job fails if a file's row count differs from the manifest, before writing (landing) and after (bronze), and before
writing if bronze holds a `_source_file` the manifest no longer lists. Bronze rows therefore always equal landed rows.

## Re-runs
The write replaces the partitions of the files it reads, so running it again does not duplicate rows. Landing is immutable
and manifests only grow. If a file disappears from the manifest while bronze still holds its rows, the load fails
(`bronze holds N file(s) missing from the landing manifest`) and writes nothing; restore the manifest, or reset
(`ingestion/README.md`) and load again.

## Clickstream sink
`clickstream.py` drains the Redpanda topic `clickstream` into Iceberg `bronze.clickstream` with Spark Structured Streaming
over Spark Connect (`python -m spark.clickstream`, or the Dagster asset `bronze_clickstream`). It uses
`trigger(availableNow=True)`: one run reads from the checkpoint (`s3a://warehouse/_checkpoints/bronze.clickstream`) to the
current end of the topic, in batches of `CLICKSTREAM_MAX_OFFSETS` (default 20,000), and ends. The first run reads from
`earliest`, `failOnDataLoss` is true. It logs in with `REDPANDA_PASSWORD` (ADR-0013).

| Column | Type | Content |
|---|---|---|
| `value` | string | the raw JSON event |
| `kafka_partition`, `kafka_offset` | int, bigint | where the event sat in the topic |
| `kafka_timestamp` | timestamp | broker time of the record |
| `_ingested_at` | timestamp | when the batch ran |

Delivery is at-least-once: a kill between the Iceberg commit and the checkpoint replays that batch, so bronze may hold
duplicates and silver deduplicates by `event_id`. Never name a column `_partition` (an Iceberg metadata column).
The asset declares the Dagster pool `iceberg_writes` (limit 1 in `dagster.yaml`), shared with table maintenance (#122).
To start over, drop the table, delete the checkpoint prefix and delete the topic together (`make reset CONFIRM=yes` does all three).

## Maintenance
`maintenance.py` (`python -m spark.maintenance`, or the Dagster asset `iceberg_maintenance`, job `maintenance`) calls, per table of
`bronze`, `silver` and `gold`, `rewrite_data_files`, `rewrite_manifests`, `expire_snapshots` and `remove_orphan_files` in that
order (ADR-0005 s6). Orphan removal uses `prefix_listing => true`, only files older than 24 h at least, and is a dry run until
`orphan_dry_run: false` is set in the run config. The asset shares the pool `iceberg_writes` with the clickstream sink.
