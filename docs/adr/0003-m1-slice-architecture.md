# ADR-0003: M1 slice architecture

- Status: accepted; the static S3 credentials of sections 3 and 4 are replaced by ADR-0014
- Tag: **team** (tool/stack choices inside the approved M1 scope; the departures from ADR-0002 are listed in section 8 and need no executive decision)
- Date: 2026-12-11
- Deciders: Staff Engineer
- Inputs: `docs/milestones/M1.md`, `docs/research/0002-m1-slice-stack.md` (versions, configs, unknowns), ADR-0002

## Context
M1 is one path: generated `orders` files land in object storage, Spark loads bronze, dbt builds silver and gold, Dagster
orchestrates, and Trino and DuckDB read the same Iceberg tables through Polaris. The research note gives pins and configs; this ADR
fixes the choices the platform-engineer (P1, P2) and data-engineer (D1-D4) build against. Items listed in section 9 are unverified
until first boot (P1 proves them), and a failed proof reopens this ADR.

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
- **Postgres**: one instance shared by Polaris and Dagster. An init script creates two dedicated roles, `polaris` and `dagster`
  (the superuser `postgres` is used only by that script), the databases `polaris` and `dagster` owned by them, and the schema
  `polaris_schema` with `USAGE` and `CREATE` granted to `polaris` (a documented Polaris requirement, not an open question).
- **Polaris**: `relational-jdbc` metastore on that Postgres. Bootstrap is an idempotent one-shot job (`polaris-admin-tool`) that
  runs on every `make up`, followed by a one-shot **catalog-init** job (a small curl/jq image calling the Polaris management and catalog
  APIs: creates the catalog, the pipeline principal and its grants, the namespaces; **idempotent**, safe to re-run). Neither job needs a
  health check or a host port, but both are `core` services with a `mem_limit` and **count toward the `core` budget** (section 8),
  because `scripts/budget.py` sums every rendered service. The admin tool is a JVM, so it also sets `-Xmx` at most 70% of its limit.
- **Trino**: single node, Iceberg connector with the REST catalog, catalog name **`lakehouse`**.
- **Spark**: one long-running container running a **Spark Connect** server (`local[*]`, no master/worker), listening on an
  **internal-only** port (15002, not published to the host, not in `ports.toml`). Dagster's code-location image holds only the thin
  Spark Connect client (`pyspark-client`) and sends the bronze job to it, so the Spark driver and all Iceberg work stay inside the
  Spark container's memory limit. **The Docker socket is not mounted into any container** (no `docker exec` from Dagster).
- **Dagster**: webserver plus daemon sharing one code-location image that also contains dbt and the DuckDB client. **There is no
  separate dbt runner container** (see section 8).

### 3. Storage and catalog layout
- Two buckets: **`landing`** (raw generated files, plain Parquet or CSV, not Iceberg, laid out Hive-style as `orders/dt=YYYY-MM-DD/`; the same `<source>/dt=YYYY-MM-DD/` rule applies to every landing source added in M2) and
  **`warehouse`** (Iceberg data and metadata, owned by Polaris).
- One Polaris catalog **`lakehouse`**, `INTERNAL` type, default base location `s3://warehouse/`, storage config
  `stsUnavailable: true`, `pathStyleAccess: true`, `endpoint` and `endpointInternal` set to `http://seaweedfs-s3:8333`.
- Namespaces **`bronze`**, **`silver`**, **`gold`**. Tables: `bronze.orders`, `silver.orders`, `gold.daily_revenue`,
  `gold.orders_by_status` (the M1 minimum; names can grow in M2 but are not renamed).
- dbt `database` = `lakehouse`; a `generate_schema_name` override makes dbt use `silver` and `gold` as-is (no prefixing).
- **Amendment (P1, authorised by the Staff Engineer):** catalog-init sets the catalog property
  `polaris.config.drop-with-purge.enabled=true`. Trino's Iceberg `DROP TABLE` always requests a purge and dbt-trino drops tables,
  and Polaris refuses both by default. Risk: the shared pipeline principal can permanently delete table data under the
  allowed location `s3://warehouse/` (not `landing`). Accepted for M1: the data is regenerable from the seeded generator and the
  stack is localhost-only. Revisit in M3 with per-persona grants. The catalog name is the variable `POLARIS_CATALOG`
  (default `lakehouse`) and the endpoints are `S3_ENDPOINT` and `POLARIS_URL`; no file hard-codes them.

### 4. Credentials and clients
- No STS and no vended credentials in M1. Every client (Polaris itself, Trino, Spark, DuckDB, dbt through Trino) uses **static
  SeaweedFS S3 credentials**, set explicitly on the client, and **must not** send `X-Iceberg-Access-Delegation` (Polaris answers 400).
  Clients ignore the `endpoint` Polaris returns and set their own S3 endpoint (container clients `seaweedfs-s3:8333`, host clients
  `127.0.0.1:8333`).
- Catalog access uses two Polaris principals: a **root/admin** one created by the bootstrap job (used by bootstrap and catalog-init
  only) and a **pipeline** one created by catalog-init (see "Pipeline principal" below), used by Trino, Spark, dbt and DuckDB. There is no per-user
  identity until M3 (Keycloak).
- Secrets are generated into a git-ignored `.env` (mode 0600, never overwritten) from `.env.example`. Secret **values** exist
  only in `.env` and reach containers only through Compose variable interpolation, never hard-coded in images, configs or scripts,
  so M6 can swap the supply mechanism. The variable **names** are defined in `.env.example` and are the contract:
  `POSTGRES_PASSWORD` (init script only), `POLARIS_DB_PASSWORD`, `DAGSTER_DB_PASSWORD`, `POLARIS_ROOT_CLIENT_ID`,
  `POLARIS_ROOT_CLIENT_SECRET`, `POLARIS_PIPELINE_CLIENT_ID`, `POLARIS_PIPELINE_CLIENT_SECRET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`.
  One place needs a secret **inside a file**: SeaweedFS's `s3.json` identities file, which its entrypoint renders at container start
  from `S3_*` into a tmpfs (never committed, never baked into an image). Polaris's own S3 access uses environment variables mapped
  from `S3_*` (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`) plus `AWS_REGION` (any fixed value, for example `us-east-1`); that
  Polaris picks these up for its metadata reads and writes is unverified and listed in section 9. All ports bind `127.0.0.1`
  (ADR-0002 s5).
  Amended (#458): the names are now declared in `deploy/secrets.toml` (kind and purpose per secret), no longer in
  `.env.example`; `.env` still holds the values.
- **Pipeline principal:** catalog-init creates it with the root credentials, grants its catalog role `CATALOG_MANAGE_CONTENT` on
  `lakehouse`, and sets its credentials to `POLARIS_PIPELINE_CLIENT_ID/SECRET`. Polaris's spec says a reset client id must have been
  generated by the service, so whether a supplied pair is accepted is a P1 proof item (section 9). If it is rejected, this ADR is
  amended: catalog-init writes the Polaris-generated pair to a Compose `secrets:` file that consumers read (git-ignored, mode 0600),
  and the `.env` names `POLARIS_PIPELINE_*` are dropped.

### 5. Spark
Spark Connect server in one container (`local[*]`), Iceberg REST catalog `lakehouse` configured **on the server** via OAuth2 client
credentials (pipeline principal), `S3FileIO` with the static S3 key. Driver memory 2g inside a 3 GiB `mem_limit`. The Iceberg
runtime and AWS bundle JARs are **baked into the image** (no download at start), together with `hadoop-aws` (and its matching AWS SDK
bundle) at the version that matches Spark 4.1.4's bundled Hadoop, because Spark reads the plain Parquet/CSV `landing` files through
`s3a://` with path-style access and the same static key (the exact version is a section 9 item). The Dagster image pins
`pyspark-client==4.1.4` (same version as the server). The Connect port is unauthenticated, reachable only from containers on the
Compose network, which already hold the same secrets; this is accepted for M1 (same posture as Trino without auth) and revisited in
M3. Spark owns only the **landing to `bronze.orders`**
append (adds `_ingested_at` and `_source_file`); silver and gold are dbt, not Spark. Fallback if Spark Connect misbehaves with the
Iceberg catalog: run the bronze job as a one-shot `spark-submit` container started by Compose (not by Dagster), recorded as an
amendment here. That fallback gives up triggering Spark from the Dagster asset graph (the asset would only check for the table), so
it is a last resort and reopens the D4 design.

**Amendment (2026-12-14, P2):** the full AWS SDK bundle that `hadoop-aws` 3.4.2 declares is not baked in. `iceberg-aws-bundle`
already contains the SDK (2.54.17), and a second bundle (2.29.52) would put two SDK versions on one classpath. The image adds only
`s3-transfer-manager` and `apache-client` at 2.54.17. An Iceberg upgrade must move these two with it.

### 6. dbt adapter and orchestration
- **dbt-trino.** dbt-spark would need a Thrift Server (an always-on extra JVM, +1-2 GiB) and would make dbt a different engine from the
  Trino side of the parity check. Materializations are `table`, `view` and `incremental`; no materialized views.
- Dagster asset graph (manual materialization): `generated_orders` -> `landing_files` -> `bronze_orders` (Spark) -> dbt assets
  (silver, gold) via `dagster-dbt`, with a `DagsterDbtTranslator` mapping the dbt source to `bronze_orders` so lineage runs end to
  end. Dagster uses the shared Postgres for run storage.

### 7. DuckDB read path
DuckDB runs **inside the Dagster code-location container** (the M1 parity check is a Dagster asset there), so it takes its secrets
through the same Compose variables as everything else; the `iceberg` and `httpfs` extensions are **pre-installed in the image**.
Host-side DuckDB (S3 endpoint `127.0.0.1:8333`) is a developer convenience that reads values from the developer's `.env`; it is not
part of M1 acceptance. REST `ATTACH` against Polaris with the pipeline principal and an S3 secret with
`URL_STYLE 'path'`. Fallback (documented, used only if attach fails): `iceberg_scan` on the table's current metadata JSON, then
PyIceberg. Whichever path the parity check uses is named in its output.

### 8. Departures from ADR-0002 (profile budgets are unchanged; two host ports become unused)
| ADR-0002 says | This ADR | Effect |
|---|---|---|
| SeaweedFS "master, volume, filer, S3" | one `weed server` container | fewer limits to sum; the four host ports stay as in `ports.toml` |
| `etl` includes a dbt runner | dbt lives in the Dagster code-location image | no separate container, no port (already exempt) |
| `ports.toml` has `spark-master-ui` 8091 | no Spark master in `local[*]` | port 8091 stays reserved and unused; P2 removes the entry if nothing uses it |
| Spark 4040 UI, history 18080 | UI is served by the Connect server (4040); history server not deployed in M1 | 18080 reserved, unused |
| (research note 0002, not ADR-0002) Spark one-shot driven by Dagster | Spark Connect server, always running | Spark's 3.0 GiB is resident, not on demand; no Docker socket anywhere |
Proposed limits (GiB, estimates, counting every rendered service because `scripts/budget.py` sums them all): SeaweedFS 1.0,
Postgres 0.5, Polaris 1.0 (`-Xmx700m`), Trino **2.5** (`-Xmx1700m`, reduced from the research note's 3.0 to make room), Polaris
bootstrap job 0.5 (`-Xmx320m`), catalog-init 0.0625: `core` = 5.5625 of 6. Spark 3.0, Dagster webserver 1.0, Dagster daemon +
code location 1.5: `etl` = 5.5 of 7. `core+etl` = 11.06 of 13. Trino at 2.5 is the figure most at risk from the 1M-row scale knob:
if it needs more, the resize PR states its "RAM impact". `core` must stay at or under 6, so any resize past that is an **ADR-0002
budget amendment** (move budget from `etl`, whose estimate leaves 1.5 of slack, keeping `core+etl` at 13), not a quiet limit change.
Postgres at 0.5 serves two consumers and may be tight: it is measured at the M1 demo, and the first resize is a P1 PR stating its
"RAM impact".

### 9. Proof order for P1 (the design depends on it)
1. Polaris bootstrap plus creating catalog `lakehouse` against SeaweedFS (`stsUnavailable`, no `roleArn`), the pipeline principal with
   its supplied credentials (section 4), and the namespaces.
2. Trino `CREATE SCHEMA` and `CREATE TABLE AS` through Polaris.
3. Spark Connect write to `bronze`.
4. DuckDB attach and read (from the code-location container).
A failure at 1 or 4 reopens this ADR (fallbacks: a minimal MinIO-compatible STS path or direct metadata reads, decided then).
Unverified items P1 must confirm and record in its PR: the `weed server` S3 identity flag, the admin-tool datasource property names,
health-check binaries in the Polaris and Trino images, that Polaris uses the `AWS_*` environment variables for its own S3 access, that Spark Connect works with the Iceberg REST
catalog, the `hadoop-aws` version matching Spark 4.1.4 for `s3a://` reads, and whether
Iceberg 1.12 clients and Polaris 1.9.1 agree on the default table format version.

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
