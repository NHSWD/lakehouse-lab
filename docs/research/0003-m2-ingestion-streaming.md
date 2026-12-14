# 0003 - M2 ingestion and streaming

Date: 2026-12-14. Author: researcher. Issue: #115 (R2). Input for A2 (ADR-0005, ADR-0002 amendment).
**[V]** verified in the spike below or from a primary source today; **[I]** inference; **[U]** open.

## Question
Can the M2 ingestion, streaming, maintenance, notebook and snapshot choices in `docs/milestones/M2.md` be built on the M1 stack,
and which clickstream sink fits the RAM budget?

## Method
An isolated copy of `core`+`etl` (Compose project `m2spike`, fresh volumes, same images as M1) on the M1 Max, plus throwaway
containers for Redpanda, the sinks, a mock REST API, dlt and JupyterLab. All removed afterwards; the `lakehouse` volumes were
not touched. Probe scripts were not committed. Memory is the cgroup `memory.peak` of the container (idle values: `docker stats`).

## Summary
| Topic | Recommendation |
|---|---|
| Sink | Spark Structured Streaming over Spark Connect, run by Dagster as `availableNow` runs. No new container. |
| Broker | `redpandadata/redpanda:v26.3.2`, `--mode dev-container --smp 1 --memory 512M` |
| REST | dlt 1.33.0 + dagster-dlt 0.29.33; build the landing manifest ourselves |
| Maintenance | Iceberg `CALL` procedures; `remove_orphan_files` needs `prefix_listing => true` |
| Notebooks | own image from the pinned `python:3.12-slim` |
| SCD2 | dbt snapshot works; the incremental-model fallback is not needed |

## 1. dlt and dagster-dlt
- Versions [V, PyPI]: `dlt` 1.33.0 (2026-12-02), `dagster-dlt` 0.29.33 (2026-12-10; requires `dagster==1.13.33`, `dlt>=0.4`).
  Install `dlt[filesystem,parquet]`.
- Pins [V]: `uv pip compile` of `requirements.in` + the two packages resolves, but `boto3` drops from 1.44.23 to 1.43.117
  (`s3fs` -> `aiobotocore` 3.10.0 caps `botocore`). Regenerate `requirements.txt`; do not `pip install` on top (breaks `pip check`).
- SeaweedFS [V]: `filesystem(bucket_url="s3://landing", credentials={aws_access_key_id, aws_secret_access_key,
  endpoint_url, region_name})` worked with no extra addressing-style setting, writing Parquet.
- `rest_api` source [V]: page-number pagination, `updated_since={incremental.start_value}`, and 429 with `Retry-After` was retried.
- `dagster-dlt` [V]: `@dlt_assets` materialized; asset key `dlt_shop_customers`, metadata includes `rows_loaded` and `jobs`.
- **State survives a fresh container** [V]: three runs, each in a new container. Run 2 restored the cursor from the destination,
  requested `updated_since=2026-01-01...` and loaded 0 rows; run 3 (one simulated day later) loaded exactly the 5 changed rows.
  No volume is needed. State files live in `<dataset>/_dlt_pipeline_state/` (dlt keeps the last 100 [V, docs]).
- **Load metadata cannot be the manifest** [V]: `_dlt_loads/<schema>__<load_id>.jsonl` holds `load_id`, `schema_name`,
  `status`, `inserted_at` and a schema hash: no file names, row counts or checksums. After each successful load, list
  `**/<load_id>.*.parquet` and append `{key, rows, sha256}` to `_manifests/<source>/manifest.json`.
- Layout [V]: `{table_name}/dt={YYYY}-{MM}-{DD}/{load_id}.{file_id}.{ext}` with `dataset_name="shop"` gives
  `landing/shop/customers/dt=.../`. That differs from ADR-0003's `<source>/dt=`, and `dt` is the load date, not the simulated
  day. A2 picks the path. The Spark loader must read data paths only, never the `_dlt_*` folders or `init`.
- Set `RUNTIME__DLTHUB_TELEMETRY=false` [I: set in the spike, outbound traffic not checked].
- **pyarrow** [V]: already in the Dagster image (26.0.1, via `pyspark-client`), so no image growth; 155 MB on disk. Resident:
  +48 MiB on import, +84 MiB more writing 100k rows. Peak RSS of a whole dlt run (250 rows) was 232 MiB; the daemon idles at
  279 MiB of its 1.5 GiB.

## 2. Redpanda
- [V] `redpandadata/redpanda:v26.3.2` (2026-12-09), index digest
  `sha256:ba4172f2ca0b196344b96a41e0ce557ddd3fab46523b0724df313ab87886ecdd`, `linux/arm64` and `linux/amd64`.
- Flags [V]: `redpanda start --mode dev-container --smp 1 --memory 512M --kafka-addr internal://0.0.0.0:9092
  --advertise-kafka-addr internal://redpanda:9092`. Dev-container mode adds `--reserve-memory=0M --overprovisioned
  --unsafe-bypass-fsync` (not durable; fine for a lab).
- Memory [V]: 138 MiB idle, 154 MiB after 100k events, peak 234 MiB over the whole spike. `mem_limit` 1g is ample; 768m would do [I].
- Health [V]: `curl -sf localhost:9644/v1/status/ready`. Host access on 19092 needs a second (external) listener [U].
- License: source-available Community License, free up to 50 cores [V, docs]; Iceberg Topics is an enterprise feature. No cost here.

## 3. Sink options
Input: JSON events of about 200 bytes, 3 partitions.

| | Spark Structured Streaming | PyIceberg consumer | Redpanda Connect 4.115.6 |
|---|---|---|---|
| New container | no | yes | yes |
| Measured memory | inside Spark's 3 GiB, table below | peak 217 MiB (1k-row batches), 243 MiB (10k) | peak 276 MiB (Parquet to S3) |
| 100k backlog | 5.5 s | 16.6 s / 11 s | under 40 s (tuned) |
| Delivery | checkpoint + Iceberg sink | at-least-once (append, then commit offsets) | no formal guarantee for `iceberg` output [V, docs] |
| Catch | 4 extra JARs | second bronze writer; own schema, offsets, maintenance | `iceberg` output needs an Enterprise license |

Spark container memory, cumulative in one JVM (driver heap 2g) [V]:

| Point | Peak MiB |
|---|---|
| idle after start | 393 |
| after a 100k-row batch job | 863 |
| after `availableNow` drain of 100k events | 1132 |
| after 5 min continuous (5 s trigger, 500 ev/s, 150k rows, 183 files) | 1579 |
| plus all maintenance procedures, stream query still active | **2334** (76% of 3 GiB) |

- **Redpanda Connect** [V]: the `iceberg` output refused to start ("requires a valid Redpanda Enterprise Edition license"), so
  it is out (cost). Its open-source `aws_s3` + `parquet_encode` path only lands files and still needs a Spark load. The `redpanda`
  input with defaults consumed about 5k of 100k in a minute (not investigated); `kafka_franz` with `checkpoint_limit: 20000` drained.
- **Spark** [V]: reading Kafka and `toTable()` work over Spark Connect from the Dagster container with `pyspark-client`.
  100k + 150k events arrived with no loss or duplicates; a rerun with no new data added nothing; after a Spark restart between
  runs, the checkpoint resumed correctly (63,000 rows produced, 63,000 in bronze).
- **Recommendation**: `trigger(availableNow=True)` + `awaitTermination()` from a scheduled Dagster asset. A continuous query
  also works and keeps running after the client exits, but a new session sees no active streams [V], so Dagster could neither
  monitor nor stop it. No sink container, so the M2 `etl` estimate of 7.4 GiB stands.
- JARs for `deploy/compose/spark/Dockerfile` (Maven Central; SHA-256 of the downloaded files):
  - `spark-sql-kafka-0-10_2.13-4.1.4` `94f9514f64b319aa31c3b2061bf2fb75700f82e14845fda71337a13696855710`
  - `spark-token-provider-kafka-0-10_2.13-4.1.4` `b641257bf720279865206a9cd8d69691c8004bc18e653829c6e1aa1d748c6716`
  - `kafka-clients-3.9.1` `7568b998572d256f0b7bc0afdc1b7a2588b8b08415c62ce314c864a6851ae9d9`
  - `commons-pool2-2.12.1` `5273c8bc8c0dca2211175c0d27efbd7228efae99689aac001a8e1ef8e872e9ef`
- Checkpoint [V]: `s3a://warehouse/_checkpoints/<table>` works on SeaweedFS. Keep it outside every table location.
  A reset must drop table, checkpoint and topic data together [I].
- **Never name a column `_partition`** [V]: it is an Iceberg metadata column; writes succeed but `rewrite_data_files` then fails.
  Use `kafka_partition`, `kafka_offset`.
- [U] Killing Spark in the middle of a batch; memory over runs much longer than 5 minutes.

## 4. Maintenance over Spark Connect with Polaris
`CALL lakehouse.system.<procedure>(table => 'bronze.x', ...)` on the streamed 150k-row table [V]:

| Procedure | Result |
|---|---|
| `rewrite_data_files` | 183 files -> 1 (after renaming `_partition`) |
| `rewrite_manifests` | 61 -> 1 |
| `expire_snapshots(older_than => now, retain_last => 1)` | removed old manifests and the 183 replaced data files |
| `remove_orphan_files(dry_run => true)` | **fails**: `No FileSystem for scheme "s3"` (lists through Hadoop) |
| same + `prefix_listing => true` | runs (lists through S3FileIO), 0 orphans reported |
| same with `older_than` under 24 h | refused by Iceberg |

Trino returned 150,000 rows, all distinct, afterwards. Order: rewrite data, rewrite manifests, expire, then orphans.
[U] That `prefix_listing` actually **finds** a planted orphan on SeaweedFS: it needs an object older than 24 h, which the spike
could not create. D10 should keep `dry_run` until one has been observed. [U] Rewrites concurrent with active appends.
Arguments and defaults: Iceberg `spark-procedures.md` at tag `apache-iceberg-1.12.0`.

## 5. JupyterLab image
- Official option: `quay.io/jupyter/base-notebook:lab-4.6.7`, arm64 and amd64, `sha256:5a0d8b4a4453...ddb3` [V]. The same
  build is tagged `python-3.14`; `pyspark-client` on it was not tested [U].
- **Recommendation**: build from the Dagster image's pinned `python:3.12-slim` digest with `jupyterlab==4.6.7`, `duckdb==2.0.1`,
  `trino==0.341.0`, `pyspark-client==4.1.4`, `pandas` (hash-lock them), so client versions match the servers.
- [V] Such an image (877 MB): idle 69 MiB; peak 360 MiB running one notebook that read the same table with DuckDB
  (`ACCESS_DELEGATION_MODE 'none'`), the Trino client and Spark Connect. 0.75 GiB fits one active kernel; a second may not [I].
- Run `INSTALL httpfs/iceberg/avro` as the **runtime user** at build time, else DuckDB cannot find the extensions [V].
- [U] Token auth from `.env` (`JUPYTER_TOKEN`) and the health check.

## 6. dbt-trino snapshots on Iceberg
- [V] dbt-core 1.12.8 / dbt-trino 1.12.0: `timestamp` and `check` strategies, plus `hard_deletes: invalidate`, ran with correct
  validity windows; reruns merged 0 rows. Tables are Iceberg v2; `MERGE` wrote position deletes, which DuckDB read the same as Trino.
- No `current_timestamp` override was needed, although dbt docs suggest one for Iceberg. `check` stamps have millisecond precision.
- For D9: use `timestamp` on the source `updated_at` (deterministic windows). The first version starts at the first
  `updated_at`, so point-in-time fact joins need it backdated for earlier orders. A snapshot sees only the state at run time.

## Sources (accessed 2026-12-14)
- PyPI JSON: <https://pypi.org/pypi/dlt/json>, <https://pypi.org/pypi/dagster-dlt/0.29.33/json>
- dlt filesystem destination: <https://dlthub.com/docs/dlt-ecosystem/destinations/filesystem> (current docs)
- Redpanda image tags: <https://hub.docker.com/r/redpandadata/redpanda/tags>;
  licensing: <https://docs.redpanda.com/current/get-started/licensing/overview>
- Connect `iceberg` output: <https://docs.redpanda.com/connect/components/outputs/iceberg/> (introduced 4.82.0)
- Iceberg 1.12.0 procedures:
  <https://raw.githubusercontent.com/apache/iceberg/apache-iceberg-1.12.0/docs/docs/spark-procedures.md>
- dbt-trino configs: <https://docs.getdbt.com/reference/resource-configs/trino-configs>
- Spark 4.1.4 Kafka connector POM: <https://repo1.maven.org/maven2/org/apache/spark/spark-sql-kafka-0-10_2.13/4.1.4/>
- Jupyter image: <https://quay.io/repository/jupyter/base-notebook>
