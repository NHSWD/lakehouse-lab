# ADR-0005: M2 ingestion, streaming and star-schema architecture

- Status: accepted
- Tag: **team** (tool choices inside the approved M2 plan, #114; flagged in the next brief)
- Date: 2026-12-14
- Deciders: Staff Engineer
- Inputs: `docs/milestones/M2.md`, `docs/research/0003-m2-ingestion-streaming.md` (measurements, pins, unknowns), ADR-0002, ADR-0003

## Context
M2 adds batch, REST and streaming ingestion, a star schema, table maintenance and notebooks to the M1 slice. This ADR fixes the
contracts the M2 tasks (#117-#123, #89) build against. Research note 0003 has the evidence; it is not repeated here.

## Decision

### 1. Landing is immutable (#89)
- A run only adds files and extends the manifest. It never deletes or overwrites a data file (this replaces the M1 generator's
  cleanup). Rerunning the same input is a no-op; a key that exists with different content fails the run.
- One cumulative manifest per entity, `_manifests/<entity>/manifest.json` (`orders`, `order_items`, `customers`, `products`), lists `{key, rows, sha256}` for every file.
  `rows_written` and the generator's injected-row counts are totals over all runs. Data is written first, the manifest last.
- The bronze loader reads only listed files. It **fails before writing** if bronze holds a `_source_file` that the manifest no
  longer lists.
- Corrections go through `make reset CONFIRM=yes` and a fresh load. A stack loaded by M1 needs this once.

### 2. Sources and layout
| Entity | Path into landing | Landing format and path |
|---|---|---|
| `orders`, `order_items` | generator batch files | CSV, `<entity>/dt=YYYY-MM-DD/` (order date) |
| `customers`, `products` | shop API, pulled by dlt | Parquet, `shop/<entity>/dt=YYYY-MM-DD/` (load date) |
| clickstream | producer to Redpanda | none; goes from the topic to bronze |

`shop/<entity>` amends ADR-0003 s3 (`<source>/dt=`): it is the layout dlt's `dataset_name` produces, and the one that was
tested. Readers never touch the `_dlt_*` folders.

All sources derive from one seed. **Simulated days:** day 0 is the initial history; day N adds that day's orders and changes a
few addresses, emails and prices, as a pure function of `(seed, N)`. A valid order's `amount` equals the sum of its items.
Initial records carry `updated_at` = the history start date, so the first `dim_customer` version covers every order.

### 3. Shop API and dlt
- `shop-api` is a small container in `etl`, internal port only, serving `/customers` and `/products` with page-number
  pagination, `updated_since`, `as_of_day` and an occasional `429` with `Retry-After`. It keeps no state: the caller passes the
  simulated day. It also serves a few invalid records, deterministically.
- `dlt[filesystem,parquet]` 1.33.0 with `dagster-dlt` 0.29.33, run inside the code-location container. `rest_api` source,
  incremental on `updated_at`, `append`. State lives in the destination, so no volume. `RUNTIME__DLTHUB_TELEMETRY=false`.
  The `requirements.txt` lock is regenerated (it moves `boto3` down).
- dlt's load metadata cannot be the manifest, so the asset builds it. The manifest also records `load_ids`. Each run first
  adds the files of completed dlt loads whose id is not recorded (a crash after a load loses nothing), then loads and records.
  A file removed from a recorded load is not re-added.

### 4. Streaming (stops at bronze)
- **Broker:** `redpandadata/redpanda:v26.3.2` (pinned by digest), `--mode dev-container --smp 1 --memory 512M`, `mem_limit`
  768 MiB, health check on `:9644/v1/status/ready`. **No host port:** only containers use it, so the Redpanda ports reserved in
  ADR-0002 s5 stay unused and out of `ports.toml`. Redpanda Community License (source-available, no cost).
- Redpanda data is on a named volume, so `make down` keeps topic offsets in step with the checkpoint and `make reset` drops
  table, checkpoint and topic together.
- **Producer:** a one-shot Compose service (about 64 MiB) that creates the topic `clickstream` (3 partitions) if missing, sends
  a deterministic set of JSON events and exits. `make up` must not start it (`scale: 0`, run with `docker compose run`;
  #120 proves this). The budget guard
  counts a `scale: 0` service as 0, so s8 reserves the producer's 0.0625 GiB by hand.
- **Sink:** Spark Structured Streaming over Spark Connect, run by a Dagster asset with `trigger(availableNow=True)` and
  `awaitTermination()`. No sink container and no continuous query (a new session could not monitor or stop it).
  Checkpoint: `s3a://warehouse/_checkpoints/bronze.clickstream`, outside every table location.
- The reader sets `startingOffsets=earliest` (the streaming default is `latest`, which would skip everything produced before
  the first run) and keeps `failOnDataLoss=true`.
- `bronze.clickstream` keeps the raw JSON string plus `kafka_partition`, `kafka_offset`, `kafka_timestamp`, `_ingested_at`.
  **No column is ever named `_partition`** (an Iceberg metadata column; maintenance then fails). Delivery is at-least-once;
  silver removes duplicates by `event_id`.
- The Spark image gains the four Kafka connector JARs listed with their SHA-256 in research note 0003 s3.

### 5. Star-schema contract (dbt on Trino, batch)
Silver keeps one typed table per entity. Orders, order items and clickstream drop duplicates and invalid rows; customers and
products keep the latest valid version per key. M1 gold tables keep their names.

| Gold table | Grain | Keys and notes |
|---|---|---|
| `dim_customer` | one row per customer version | `customer_key` (hash of id and `valid_from`), `customer_id`, `valid_from`, `valid_to` (null = current), `is_current`; windows are `[valid_from, valid_to)` |
| `dim_product` | one row per product, current values | `product_id` |
| `dim_date` | one row per day | `date_key` (date) |
| `fct_order_items` | one row per order item | `order_item_id`, `order_id`, `customer_key` (version at `order_ts`), `product_id`, `date_key`, `quantity`, `unit_price`, `line_amount` |
| `fct_page_views` | one row per page-view event | `event_id`, `session_id`, `customer_key` and `product_id` (null when anonymous or not a product page), `date_key`, `event_ts` |

- SCD2 is a dbt snapshot with the `timestamp` strategy on `updated_at`. It sees only the state at run time, so it runs once per
  simulated day.
- PII columns (customer name, email, phone, address) carry `meta: {pii: true}` in the dbt YAML from the source onward, for M3.

### 6. Iceberg maintenance
Dagster jobs call `lakehouse.system.*` through Spark Connect in this order: `rewrite_data_files`, `rewrite_manifests`,
`expire_snapshots`, `remove_orphan_files`. Orphan removal needs `prefix_listing => true` and **stays `dry_run`** until it has
been seen to find a planted orphan (#122). `expire_snapshots` age and `retain_last` are run config, so the demo can expire
fresh snapshots. Rewrites during active appends are unverified, so maintenance and the sink never run at the same time: both
declare one Dagster concurrency pool (#120 on the sink, #122 on maintenance). A pool is unlimited until a limit is set:
#120 sets it to 1 in `dagster.yaml`.

### 7. JupyterLab
Own image from the pinned `python:3.12-slim` with hash-locked `jupyterlab==4.6.7`, `duckdb==2.0.1`, `trino==0.341.0`,
`pyspark-client==4.1.4` and `pandas`; DuckDB extensions installed as the runtime user. Port 8888 on `127.0.0.1`,
`JUPYTER_TOKEN` from `.env` (a new name in the ADR-0003 s4 contract). `mem_limit` 768 MiB, sized for one active kernel.
Notebooks hold the pipeline principal and the static S3 key, like the other containers; accepted while the stack is
localhost-only, revisited in M3.

### 8. RAM
`etl` grows from 7 to 8 GiB (ADR-0002 amendment). Planned limits in GiB: Spark 3, Dagster 2.5, Redpanda 0.75, JupyterLab 0.75,
shop API 0.125, producer 0.0625: 7.1875. Measured Spark peak with streaming and all maintenance procedures was 2.3 of 3 GiB.

## Alternatives considered
- **PyIceberg consumer:** a new container and a second bronze writer with its own offsets and maintenance.
- **Redpanda Connect:** its Iceberg output needs an Enterprise license (cost).
- **dlt writing Iceberg directly:** breaks the single landing/bronze pattern and the manifest check.
- **Deleting bronze rows for files dropped from the manifest:** a truncated manifest would silently delete data.
- **SCD2 as an incremental model:** not needed, the snapshot worked in the spike.

## Consequences
- Landing only grows until a reset.
- `core+etl+governance` is now exactly 20 GiB: M3 has no slack at profile level.
- Unverified, to be proved by their tasks: Spark killed mid-batch (#120), long streaming runs (#120), orphan detection on
  SeaweedFS (#122), token auth and the JupyterLab health check (#118).

## Review
Revisit at the M2 demo with `docker stats` measurements, together with the ADR-0002 review.
