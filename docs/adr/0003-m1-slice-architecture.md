# ADR-0003: M1 slice architecture

- Status: accepted
- Tag: **team** (tool/stack choices inside the approved M1 scope; the departures from ADR-0002 are listed in section 8 and need no executive decision)
- Date: 2026-12-11
- Deciders: Staff Engineer
- Inputs: `docs/milestones/M1.md`, `docs/research/0002-m1-slice-stack.md` (versions, configs, unknowns), ADR-0002

## Context
M1 is one path: generated `orders` files land in object storage, Spark loads bronze, dbt builds silver and gold, Dagster
orchestrates, and Trino and DuckDB read the same Iceberg tables through Polaris. The research note gives pins and configs; this ADR
fixes the choices the platform-engineer (P1, P2) and data-engineer (D1-D4) build against. Values marked *proven by P1* are
unverified until first boot, and a failed proof reopens this ADR.

## Decision

### 1. Versions (pinned as `tag@digest` in Compose; arm64 required)
SeaweedFS 4.57 · Postgres 17.12-alpine · Polaris and polaris-admin-tool 1.9.1 · Trino 484 · Spark 4.1.4 (Scala 2.13, Java 21) with
Iceberg runtime 1.12.0 (`iceberg-spark-runtime-4.1_2.13` + `iceberg-aws-bundle`) · Python 3.12 · dagster 1.13.33 / dagster-dbt
0.29.33 · dbt-core 1.12.8 + dbt-trino 1.12.0 · duckdb 2.0.1. P1 re-resolves the full multi-arch **index** digests with
`docker buildx imagetools inspect`. Fallback if the Spark 4.1 runtime misbehaves: Spark 3.5.10 with
`iceberg-spark-runtime-3.5_2.12:1.12.0` (an amendment note here, no new ADR).

### 2. Service topology
- **SeaweedFS**: one container running `weed server` (master, volume, filer, S3). Compose network alias **`seaweedfs-s3`** is the
  only S3 endpoint name used anywhere (`http://seaweedfs-s3:8333`); the research note's `seaweedfs:8333` spellings are superseded.
  Path-style access everywhere.
- **Postgres**: one instance shared by Polaris (database `polaris`, schema `polaris_schema` created by an init script) and Dagster
  (database `dagster`).
- **Polaris**: `relational-jdbc` metastore on that Postgres. Bootstrap is an idempotent one-shot job (`polaris-admin-tool`) that
  runs on every `make up`, followed by a one-shot catalog-init job. Neither job needs a health check or a host port.
- **Trino**: single node, Iceberg connector with the REST catalog, catalog name **`lakehouse`**.
- **Spark**: one container in `local[*]` mode, started idle and driven with `spark-submit` by Dagster (no master/worker).
- **Dagster**: webserver plus daemon sharing one code-location image that also contains dbt and the DuckDB client. **There is no
  separate dbt runner container** (see section 8).

### 3. Storage and catalog layout
- Two buckets: **`landing`** (raw generated files, plain Parquet or CSV, not Iceberg, laid out as `orders/dt=YYYY-MM-DD/`) and
  **`warehouse`** (Iceberg data and metadata, owned by Polaris).
- One Polaris catalog **`lakehouse`**, `INTERNAL` type, default base location `s3://warehouse/`, storage config
  `stsUnavailable: true`, `pathStyleAccess: true`, `endpoint` and `endpointInternal` set to `http://seaweedfs-s3:8333`.
- Namespaces **`bronze`**, **`silver`**, **`gold`**. Tables: `bronze.orders`, `silver.orders`, `gold.daily_revenue`,
  `gold.orders_by_status` (the M1 minimum; names can grow in M2 but are not renamed).
- dbt `database` = `lakehouse`; a `generate_schema_name` override makes dbt use `silver` and `gold` as-is (no prefixing).

### 4. Credentials and clients
- No STS and no vended credentials in M1. Every client (Polaris itself, Trino, Spark, DuckDB, dbt through Trino) uses **static
  SeaweedFS S3 credentials**, set explicitly on the client, and **must not** send `X-Iceberg-Access-Delegation` (Polaris answers 400).
  Clients ignore the `endpoint` Polaris returns and set their own S3 endpoint (container clients `seaweedfs-s3:8333`, host clients
  `127.0.0.1:8333`).
- Catalog access uses two Polaris principals created by the bootstrap job: a **root/admin** one (bootstrap and catalog-init only) and
  a **pipeline** one with a catalog role granting table read/write, used by Trino, Spark, dbt and DuckDB. There is no per-user
  identity until M3 (Keycloak).
- Secrets are generated into a git-ignored `.env` (mode 0600, never overwritten) from `.env.example`. Secret **names** are defined
  only in `.env.example` and reach containers only through Compose variable interpolation, never hard-coded in images, configs or
  scripts, so M6 can swap the supply mechanism: `POSTGRES_PASSWORD`, `POLARIS_ROOT_CLIENT_ID`, `POLARIS_ROOT_CLIENT_SECRET`,
  `POLARIS_PIPELINE_CLIENT_ID`, `POLARIS_PIPELINE_CLIENT_SECRET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`. All ports bind `127.0.0.1`
  (ADR-0002 s5).

### 5. Spark
`local[*]` in one container, Iceberg REST catalog `lakehouse` via OAuth2 client credentials (pipeline principal), `S3FileIO` with
the static S3 key. Driver memory 2g inside a 3 GiB `mem_limit`. Spark owns only the **landing to `bronze.orders`** append (adds
`_ingested_at` and `_source_file`); silver and gold are dbt, not Spark.

### 6. dbt adapter and orchestration
- **dbt-trino.** dbt-spark would need a Thrift Server (an always-on extra JVM, +1-2 GiB) and would make dbt a different engine from the
  Trino side of the parity check. Materializations are `table`, `view` and `incremental`; no materialized views.
- Dagster asset graph (manual materialization): `generated_orders` -> `landing_files` -> `bronze_orders` (Spark) -> dbt assets
  (silver, gold) via `dagster-dbt`, with a `DagsterDbtTranslator` mapping the dbt source to `bronze_orders` so lineage runs end to
  end. Dagster uses the shared Postgres for run storage.

### 7. DuckDB read path
`iceberg` and `httpfs` extensions, REST `ATTACH` against Polaris with the pipeline principal and an S3 secret with
`URL_STYLE 'path'`. Fallback (documented, used only if attach fails): `iceberg_scan` on the table's current metadata JSON, then
PyIceberg. Whichever path the parity check uses is named in its output.

### 8. Departures from ADR-0002 (profile budgets and ports are unchanged)
| ADR-0002 says | This ADR | Effect |
|---|---|---|
| SeaweedFS "master, volume, filer, S3" | one `weed server` container | fewer limits to sum; the four host ports stay as in `ports.toml` |
| `etl` includes a dbt runner | dbt lives in the Dagster code-location image | no separate container, no port (already exempt) |
| `ports.toml` has `spark-master-ui` 8091 | no Spark master in `local[*]` | port 8091 stays reserved and unused; P2 removes the entry if nothing uses it |
| Spark 4040 UI, history 18080 | UI only while a job runs; history server not deployed in M1 | 18080 reserved, unused |
Proposed limits (GiB, estimates from the research note): SeaweedFS 1.0, Postgres 0.5, Polaris 1.0 (`-Xmx700m`), Trino 3.0 (`-Xmx2g`),
`core` = 5.5 of 6; Spark 3.0, Dagster webserver 1.0, Dagster daemon + code location 1.5, `etl` = 5.5 of 7; `core+etl` = 11.0 of 13.
Postgres at 0.5 serves two consumers and may be tight: it is measured at the M1 demo, and the first resize is a P1 PR stating its
"RAM impact".

### 9. Proof order for P1 (the design depends on it)
1. Polaris bootstrap plus creating catalog `lakehouse` against SeaweedFS (`stsUnavailable`, no `roleArn`).
2. Trino `CREATE SCHEMA` and `CREATE TABLE AS` through Polaris.
3. Spark write to `bronze`.
4. DuckDB attach and read.
A failure at 1 or 4 reopens this ADR (fallbacks: a minimal MinIO-compatible STS path or direct metadata reads, decided then).
Unverified items P1 must confirm and record in its PR: the `weed server` S3 identity flag, the admin-tool datasource property names,
health-check binaries in the Polaris and Trino images, Polaris database user grants (USAGE and CREATE on `polaris_schema`), and
whether Iceberg 1.12 clients and Polaris 1.9.1 agree on the default table format version.

## Alternatives considered
- **dbt-spark with a Thrift Server**: runs transforms on the same engine as bronze, but adds a JVM and breaks Trino/DuckDB parity.
- **Spark standalone master and worker**: matches ADR-0002's UI ports, but doubles Spark's footprint for no gain at M1 scale.
- **Four SeaweedFS containers**: closer to production topology, but four limits and health checks for no M1 benefit.
- **Vended credentials via SeaweedFS STS**: the cleaner end state and the likely M3 upgrade, but unproven and the research found
  an unresolved 403 report. Static credentials first.
- **Separate dbt runner container**: matches ADR-0002's wording, costs RAM and an image for no isolation we need.

## Consequences
- P1 and D1 can start in parallel; P2 follows P1; the Polaris/SeaweedFS proof in section 9 is the first gate.
- The `.env` names in section 4 are a contract: renaming one is a change to this ADR.
- Static, shared S3 credentials mean no per-persona storage access until M3 and the vending upgrade.

## Review
Revisit after the P1 proof (section 9) and again after M1 with `docker stats` measurements, together with the ADR-0002 review.
