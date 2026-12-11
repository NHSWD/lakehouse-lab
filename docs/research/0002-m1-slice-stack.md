# 0002 - M1 slice stack (versions, arm64, config)

Date: 2026-12-11. Author: researcher. Issue: #32 (R1). Input for ADR-0003 (A1). Target: arm64 Docker on an M1 Max, profiles `core`+`etl` (13 GiB, ADR-0002).
Labels: **[V]** verified today from a primary source (Docker Hub API, PyPI, Maven Central, upstream docs/source); **[I]** inference or memory, to be proven by the platform-engineer's first boot; **[U]** unverified, open.
No stack was booted in this task (out of scope). Everything below is from docs and registries, not from a running system.

## Question
Which pinned, multi-arch images and configs make SeaweedFS + Postgres + Polaris + Trino (core) and Spark + Dagster + dbt (etl) work together as an Iceberg lakehouse without STS, readable from Trino and DuckDB?

## 1. Pins and arm64 availability
| Component | Pin | Image / package | arm64 [V] | Notes |
|---|---|---|---|---|
| SeaweedFS | `4.57` | `chrislusf/seaweedfs:4.57` | yes (also amd64) | `latest` is not used; tag list is dominated by `dev` and `.sig` tags, pin a version tag. Not `*_large_disk_rocksdb` (amd64 only). |
| Postgres | `17.12-alpine` | `postgres:17.12-alpine` | yes | 18.7 also exists; 17 chosen as conservative [I]. |
| Polaris | `1.9.1` | `apache/polaris:1.9.1` | yes | Latest release (2026-11-29). Bootstrap tool: `apache/polaris-admin-tool:1.9.1`, also arm64. |
| Trino | `484` | `trinodb/trino:484` | yes | Latest (2026-11-30). Per-arch tags `484-arm64`/`484-amd64` exist; use the multi-arch `484`. |
| Spark | `4.1.4` | `apache/spark:4.1.4-scala2.13-java21-python3-ubuntu` | yes | 4.3.0 is newest but Iceberg has no runtime for it (below). |
| Iceberg Spark runtime | `1.12.0` | `org.apache.iceberg:iceberg-spark-runtime-4.1_2.13:1.12.0` + `iceberg-aws-bundle:1.12.0` | n/a (JARs) | Maven Central lists 3.5, 4.0 and 4.1 runtimes at 1.12.0; no 4.2/4.3 runtime exists yet. |
| Python base (Dagster/dbt) | `3.12-slim` | `python:3.12-slim` | yes | Dagster supports Python 3.11-3.14. |
| dagster / dagster-dbt | `1.13.33` / `0.29.33` | PyPI | n/a | `dagster-dbt` pins `dagster==1.13.33`; they release in lockstep (libraries are 0.x of the 1.x core). |
| dbt-core / dbt-trino | `1.12.8` / `1.12.0` | PyPI | n/a | dbt-trino requires dbt-core >=1.12.0. dagster-dbt accepts dbt-core >=1.7,<1.13 on Python <3.14. |
| DuckDB | `2.0.1` | PyPI `duckdb` (+ `iceberg`, `httpfs` core extensions) | n/a | Python >=3.11. |

Digests of the multi-arch manifests as of 2026-12-11 (Docker Hub API; pin by `tag@digest` in Compose) [V]:
`seaweedfs:4.57@sha256:ac75168c...29e6f`, `polaris:1.9.1@sha256:f2a9a03f...d61c`, `polaris-admin-tool:1.9.1@sha256:813fddcd...7e56`, `postgres:17.12-alpine@sha256:69bacad2...cd67`, `trino:484@sha256:0d22d9d4...ece1`, `spark:4.1.4-...-ubuntu@sha256:847f91f8...32c7`. The platform-engineer must re-resolve full digests with `docker buildx imagetools inspect` (this note abbreviates them) and confirm they are the index digests, not a single-arch one [U].

Spark 4.1 vs 3.5: 3.5 is the safest Iceberg match (long supported), but 3.5.10 images are Scala 2.12/Java 11-17. Recommendation: **Spark 4.1.4 + Iceberg 1.12.0**; fallback `apache/spark:3.5.10` + `iceberg-spark-runtime-3.5_2.12:1.12.0` if the 4.1 runtime misbehaves [I]. Whether Polaris 1.9.1 and Trino 484 are compatible with Iceberg 1.12 clients is expected (REST spec is stable) but [U] until the first run.

## 2. Polaris on Postgres with bootstrap [V from Polaris 1.9.1 docs, Metastores > Relational JDBC]
- Persistence: `POLARIS_PERSISTENCE_TYPE=relational-jdbc`, `QUARKUS_DATASOURCE_USERNAME`, `QUARKUS_DATASOURCE_PASSWORD`, `QUARKUS_DATASOURCE_JDBC_URL=jdbc:postgresql://postgres:5432/<db>`. Default schema is `POLARIS_SCHEMA` (`...additional-jdbc-properties.currentSchema`), and **Polaris does not create it**: run `CREATE SCHEMA polaris_schema;` first (Postgres init script in `/docker-entrypoint-initdb.d`), and create a dedicated DB and user for Polaris, separate from Dagster's (ADR-0002 says the Postgres is shared) [I].
- Bootstrap (run once, as a one-shot Compose service that exits 0): `apache/polaris-admin-tool:1.9.1 bootstrap -r <realm> -c <realm>,<client-id>,<client-secret>` with the same datasource settings. Note the docs show the admin tool taking `quarkus.datasource.username/password/jdbc.url` (without `.jdbc.` for user/pass), while the server section uses `quarkus.datasource.jdbc.username` in properties form; use the exact spelling per tool and test it [U].
- Default realm is `POLARIS`; `polaris.realm-context.require-header=false` so clients need not send `Polaris-Realm` [V, `application.properties` at tag apache-polaris-1.9.1]. Use a single realm `POLARIS` and skip the header.
- Ports: API `8181`, management `8182` (`quarkus.management.port=8182`, [V]). Health endpoints are Quarkus `/q/health/ready` and `/q/health/live` on the management port [I]; confirm the image has `curl`/`wget` for a Compose healthcheck, otherwise use a TCP check or a sidecar-free alternative [U].
- Root principal is defined by the bootstrap `-c` credential; use dev-only values from the git-ignored `.env`.
- Catalog, namespaces (`bronze`, `silver`, `gold`), principal role and catalog role grants are created via the management REST API (`/api/management/v1/...`) or the `polaris` CLI in a second init step after Polaris is healthy [I]. Principal-role-to-catalog-role grants (`CATALOG_MANAGE_CONTENT`) are needed for the client principal to write [I].

## 3. SeaweedFS S3 without STS [V unless marked]
- Polaris catalog storage config (`AwsStorageConfigInfo`, spec at tag 1.9.1) has the fields we need: `endpoint` (what clients see), `endpointInternal` (what Polaris itself uses), `pathStyleAccess: true`, `stsUnavailable: true` ("effectively disables vending storage credentials to clients ... for S3-compatible storage that do not support STS"), `region`. `roleArn` is not marked required in the 1.9.1 spec.
- Polaris docs (1.9.1, S3 page): with `stsUnavailable` the client **must not** send `X-Iceberg-Access-Delegation: vended-credentials` (the server answers 400 otherwise) and must hold its own S3 credentials. A maintainer thread says the older feature flag `SKIP_CREDENTIAL_SUBSCOPING_INDIRECTION` is a POC/test shortcut and not the recommended route; `stsUnavailable` is.
- Example catalog (shape [V], values [I]):
  ```json
  {"name":"lakehouse","type":"INTERNAL",
   "properties":{"default-base-location":"s3://lakehouse/warehouse"},
   "storageConfigInfo":{"storageType":"S3","allowedLocations":["s3://lakehouse/warehouse"],
     "endpoint":"http://seaweedfs-s3:8333","endpointInternal":"http://seaweedfs-s3:8333",
     "pathStyleAccess":true,"stsUnavailable":true,"region":"us-east-1"}}
  ```
  Clients (Spark, Trino, DuckDB) run in containers or on the host and need different `endpoint` reachability. `endpoint` is what DuckDB on the host sees: it must resolve from the host (`http://127.0.0.1:8333`) while Spark/Trino in Compose need `seaweedfs-s3:8333`. Because Polaris returns one `endpoint` to clients, the pragmatic route is that clients ignore it and set their own S3 endpoint explicitly (all three do, see 4-6) [I]; this is the main thing to test first.
- SeaweedFS S3: port `8333`; identities from an `s3.json` (`identities[].credentials[].accessKey/secretKey`, `actions: Admin|Read|Write...`), passed with `-s3.config` (wiki names `-config` for `weed s3`; the exact flag on `weed server`/`weed filer` is [U], check `weed server -h` in the pinned image). Env fallback `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` grants global admin and applies only without a config. SeaweedFS also has STS (AssumeRole etc. on the same endpoint, per the STS wiki), so **vending is a later upgrade path**, not needed for M1.
- Path-style is mandatory: SeaweedFS has no per-bucket DNS, every client must enable it; the region value is required by AWS SDKs but ignored (Doris docs).
- Bucket creation (`lakehouse` warehouse bucket, `landing` bucket) is an init step (`aws s3 mb`/`weed shell`/`mc`), not automatic [I].
- Run SeaweedFS as `weed server -dir=/data -s3 ...` in a single container (master+volume+filer+S3) rather than four [I]; ADR-0002 lists four roles, a single process still satisfies the profile and saves RAM. `weed mini` additionally embeds its own Iceberg REST catalog (port 8181, see ClickHouse/Doris docs), which would clash with Polaris and is not used. A dev/test-oriented mode, so the single `weed server` is preferred [I].
- Upstream default ports: master 9333 (+19333 gRPC), volume 8080, filer 8888, S3 8333, admin UI 12535 [V for 9333/8888/8333/12535 from the wiki; 8080 and 19333 are [I]].

## 4. Spark with Iceberg REST (Polaris) [catalog keys V from Iceberg docs; Polaris-specific values I]
```properties
spark.jars.packages=org.apache.iceberg:iceberg-spark-runtime-4.1_2.13:1.12.0,org.apache.iceberg:iceberg-aws-bundle:1.12.0
spark.sql.extensions=org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions
spark.sql.catalog.lakehouse=org.apache.iceberg.spark.SparkCatalog
spark.sql.catalog.lakehouse.type=rest
spark.sql.catalog.lakehouse.uri=http://polaris:8181/api/catalog
spark.sql.catalog.lakehouse.warehouse=lakehouse
spark.sql.catalog.lakehouse.rest.auth.type=oauth2
spark.sql.catalog.lakehouse.credential=<client_id>:<client_secret>
spark.sql.catalog.lakehouse.scope=PRINCIPAL_ROLE:ALL
spark.sql.catalog.lakehouse.oauth2-server-uri=http://polaris:8181/api/catalog/v1/oauth/tokens
spark.sql.catalog.lakehouse.io-impl=org.apache.iceberg.aws.s3.S3FileIO
spark.sql.catalog.lakehouse.s3.endpoint=http://seaweedfs:8333
spark.sql.catalog.lakehouse.s3.path-style-access=true
spark.sql.catalog.lakehouse.s3.access-key-id=<key>
spark.sql.catalog.lakehouse.s3.secret-access-key=<secret>
spark.sql.catalog.lakehouse.client.region=us-east-1
```
- Do **not** set `header.X-Iceberg-Access-Delegation` (Polaris docs, section 3). `credential` is `client_id:client_secret` and `oauth2-server-uri` defaults to `v1/oauth/tokens` relative to the catalog URI [V, Iceberg REST docs]; the explicit absolute value and the scope `PRINCIPAL_ROLE:ALL` follow the Polaris quickstart pattern [I].
- Iceberg AWS support needs `iceberg-aws-bundle` next to the runtime JAR [V]. Bake both JARs into a derived image (pinned checksums) instead of `--packages`, so `make demo-m1` works offline and is reproducible [I].
- Spark mode (decision for A1): **single container, `local[*]`**, with `spark.driver.memory` about 2g. Standalone adds a master and worker, about 2 GiB more, for no benefit at 10k-1M rows [I]. Dagster runs the Spark job via `spark-submit` in the Spark container (or `docker exec`), or PySpark in the Dagster code-location image; the first keeps the heavy JVM out of Dagster [I].

## 5. Trino Iceberg REST + S3 [property names V from Trino docs; values I]
`/etc/trino/catalog/lakehouse.properties`:
```properties
connector.name=iceberg
iceberg.catalog.type=rest
iceberg.rest-catalog.uri=http://polaris:8181/api/catalog
iceberg.rest-catalog.warehouse=lakehouse
iceberg.rest-catalog.security=OAUTH2
iceberg.rest-catalog.oauth2.credential=<client_id>:<client_secret>
iceberg.rest-catalog.oauth2.scope=PRINCIPAL_ROLE:ALL
iceberg.rest-catalog.vended-credentials-enabled=false
fs.s3.enabled=true
s3.endpoint=http://seaweedfs:8333
s3.region=us-east-1
s3.path-style-access=true
s3.aws-access-key=<key>
s3.aws-secret-key=<secret>
```
- Trino 484 uses `fs.s3.enabled` (not `fs.native-s3.enabled`); legacy `hive.s3.*` properties are removed [V, Trino current docs]. `vended-credentials-enabled` defaults to `false` [V]; set it explicitly anyway.
- `iceberg.rest-catalog.oauth2.credential` is `client_id:client_secret`; `oauth2.server-uri` is optional and only needed if the token endpoint is not at the REST default [V property exists; default behaviour I]. The Polaris Trino guide (RustFS-backed) uses the same shape plus `Polaris-Realm` header, unneeded here (section 2).
- Trino single-node (coordinator+worker in one container): `query.max-memory` and JVM `-Xmx` about 2G inside a 3 GiB limit [I]. Default port 8080 (host 8090 per ADR-0002).
- Healthcheck: Trino exposes `/v1/info` (JSON with `"starting":false`) [I].

## 6. DuckDB iceberg extension against Polaris [V from DuckDB 2.0 docs unless marked]
```sql
INSTALL iceberg; INSTALL httpfs; LOAD iceberg; LOAD httpfs;
CREATE SECRET polaris (TYPE iceberg, CLIENT_ID '...', CLIENT_SECRET '...',
    OAUTH2_SERVER_URI 'http://127.0.0.1:8181/api/catalog/v1/oauth/tokens');
CREATE SECRET sw (TYPE s3, KEY_ID '...', SECRET '...', ENDPOINT '127.0.0.1:8333',
    URL_STYLE 'path', USE_SSL false);
ATTACH 'lakehouse' AS lh (TYPE iceberg, SECRET polaris, URI 'http://127.0.0.1:8181/api/catalog');
SELECT * FROM lh.gold.daily_revenue;
```
- DuckDB docs list REST catalogs "backed by S3, S3 Tables, GCS, ADLS" and show a SeaweedFS S3 secret (`URL_STYLE 'path'`, `USE_SSL false`) plus `ACCESS_DELEGATION_MODE 'vended_credentials'` for Polaris. We use the static S3 secret instead of vending (default mode), which matches `stsUnavailable`. OAuth `scope` for Polaris and whether the extension forces vended credentials against a server that answers 400 are [U]: test early.
- Writes work on SeaweedFS per DuckDB docs, but M1 only reads from DuckDB.
- The extension auto-installs from the extension repo at first use, so a demo must pre-install it or document network need; pin `duckdb==2.0.1` [I].
- **Fallback if REST attach fails:** (a) `iceberg_scan('s3://lakehouse/warehouse/gold/daily_revenue/metadata/<NNNNN>.metadata.json')` reading the table metadata location directly (look up the path with Trino `SELECT file FROM "gold"."daily_revenue$metadata_log_entries"` or via a REST `GET .../tables/<t>` `metadata-location`); or (b) the `allow_moved_paths`/`version` option for non-hint layouts [I, option names to be checked]; or (c) PyIceberg 0.12.0 (`rest` catalog, same OAuth + S3 props) to scan to Arrow, then query it in DuckDB. Option (a) needs no catalog and is the lowest-risk path.

## 7. dagster-dbt; dbt-trino vs dbt-spark
- `dagster-dbt` 0.29.33 / `dagster` 1.13.33 on Python 3.12: `DbtProject`, `@dbt_assets`, `DbtCliResource` turn dbt models into Dagster assets with lineage [I, API names from memory, verify at implementation]. Upstream assets (generate, Spark bronze) are declared as separate assets, and dbt sources are mapped to them via a custom `DagsterDbtTranslator` so lineage runs generate -> bronze -> silver -> gold [I].
- **dbt-trino vs dbt-spark (recommendation: dbt-trino 1.12.0).**
  | | dbt-trino | dbt-spark |
  |---|---|---|
  | Connection | Trino HTTP, already in `core` | needs Spark Thrift Server (or `session`), an extra always-on JVM [V: dbt-spark methods thrift/http/odbc/session; `session` needs pyspark in the dbt process] |
  | Iceberg via REST | the Trino `lakehouse` catalog (section 5) | Spark catalog (section 4), Iceberg `MERGE`/`INSERT OVERWRITE` strategies |
  | RAM | no extra service | +1-2 GiB (Thrift Server) or driver inside dbt runner [I] |
  | Parity with DuckDB check | same engine as the query side | different engine than Trino |
  | Risk | Trino materializations are `table`/`view`/`incremental` (`append`/`merge`), no `materialized_view` over REST [U] | adapter maturity on Iceberg REST [U] |
  dbt-trino keeps the dbt runner thin and avoids a second JVM, so it fits the 13 GiB budget. No dbt runner container: run `dbt` through `DbtCliResource` inside the Dagster code-location image (ADR-0002 lists a dbt runner; it may be that same image) [I]. Trino must be healthy before dbt runs; Trino is in `core`, so this holds under `etl`.
- dbt-trino against Iceberg: set `iceberg` as `database` (catalog) name `lakehouse`, schemas `silver`/`gold` created by `generate_schema_name` override so Dagster/dbt do not prefix schemas [I].

## 8. RAM estimates (inference; limits to propose, not measurements) and ports
Heap = at most 70% of `mem_limit` (ADR-0002).
| Service | Profile | `mem_limit` (GiB) | Heap/notes | Upstream default ports (V=verified) |
|---|---|---|---|---|
| SeaweedFS (`weed server`, all roles) | core | 1.0 | Go, small; raise if S3 write bursts | 9333, 8080, 8888, 8333 (see section 3) |
| Postgres | core | 0.5 | `shared_buffers` 128 MB | 5432 |
| Polaris | core | 1.0 | `-Xmx700m` (Quarkus JVM) | 8181 API, 8182 mgmt [V] |
| Polaris bootstrap + catalog init jobs | core | one-shot, 0.5 transient, not counted when exited [I] | exits 0 | none |
| Trino (single node) | core | 3.0 | `-Xmx2g`, `query.max-memory` ~1GB | 8080 |
| **core total** | | **5.5** (budget 6) | | |
| Spark (`local[*]`) | etl | 3.0 | driver 2g; one-shot via `spark-submit`, idle otherwise | 4040 UI |
| Dagster webserver | etl | 1.0 | Python | 3000 |
| Dagster daemon (+ code location with dbt) | etl | 1.5 | dbt runs here | none |
| **etl total** | | **5.5** (budget 7) | leaves 1.5 for later Jupyter/Redpanda | |
| **core+etl** | | **11.0** (budget 13) | | |
Sizes are from upstream sizing norms and experience, not measured [I]; the 1M-row scale knob is the case that can break the Spark and Trino figures. ADR-0002 host ports remain as accepted; this note does not change them. Spark's idle container could be started on demand to save RAM [I].

## Recommendation
1. Pin as in section 1 (SeaweedFS 4.57, Postgres 17.12-alpine, Polaris 1.9.1, Trino 484, Spark 4.1.4 + Iceberg 1.12.0, Python 3.12, dagster 1.13.33, dbt-core 1.12.8 + dbt-trino 1.12.0, duckdb 2.0.1), using `tag@digest`.
2. Polaris: `relational-jdbc` on the shared Postgres (own DB, `polaris_schema` pre-created), bootstrap and catalog-init as one-shot jobs, catalog `lakehouse` with `stsUnavailable: true` and `pathStyleAccess: true`; **all clients use static SeaweedFS credentials and no vended-credentials header**.
3. Spark in one container (`local[*]`), dbt-trino, DuckDB with REST attach and a direct metadata-JSON `iceberg_scan` fallback.
4. First platform task should prove, in this order: (a) Polaris bootstrap + catalog creation against SeaweedFS, (b) Trino `CREATE SCHEMA`/`CREATE TABLE AS` through it, (c) Spark write, (d) DuckDB attach. Failure at (a) or (d) changes the design (see unknowns).

## Open unknowns
- Whether Polaris 1.9.1 accepts the `AwsStorageConfigInfo` without `roleArn` and creates tables on SeaweedFS with `stsUnavailable` (one user report of a 403 on CREATE TABLE with that flag, resolution not found). Highest risk; first thing to boot-test. Polaris reads/writes metadata with its own S3 client using `endpointInternal`; which credentials it uses (env `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` on the Polaris container) is [U].
- `weed server` flag for the S3 identities file; single-container `weed server` S3 behaviour with `s3.json`.
- Polaris admin-tool property spelling, and available health-check binaries in the Polaris and Trino images.
- DuckDB: scope/OAuth handling for Polaris, behaviour without vended credentials, `iceberg_scan` option names for the fallback.
- Whether Iceberg 1.12 clients and Polaris 1.9.1 agree on the table format version defaults (v2 vs v3 features) [U].
- Full digests (abbreviated above) and image sizes (Trino 1.1 GB, Spark 0.8 GB, Polaris 0.4 GB: first pull is slow).
- RAM figures are estimates.

## Sources (fetched 2026-12-11)
- Docker Hub API tags/digests: https://hub.docker.com/v2/repositories/{apache/polaris, apache/polaris-admin-tool, trinodb/trino, chrislusf/seaweedfs, apache/spark, library/postgres, library/python}/tags
- PyPI JSON: https://pypi.org/pypi/{dagster,dagster-dbt,dbt-core,dbt-trino,dbt-spark,duckdb,pyiceberg}/json
- Maven Central: https://repo1.maven.org/maven2/org/apache/iceberg/iceberg-spark-runtime-4.1_2.13/ (and -3.5_2.12, -4.0_2.13, iceberg-aws-bundle)
- Polaris 1.9.1 Relational JDBC: https://polaris.apache.org/releases/1.9.1/metastores/relational-jdbc/
- Polaris 1.9.1 S3 config: https://polaris.apache.org/releases/1.9.1/configuration/configuring-polaris-for-production/configuring-aws-s3-cloud-storage-specific/
- Polaris MinIO/S3-compatible catalog: https://polaris.apache.org/releases/1.9.1/getting-started/creating-a-catalog/s3/catalog-minio/
- Polaris spec at tag: https://raw.githubusercontent.com/apache/polaris/apache-polaris-1.9.1/spec/polaris-management-service.yml
- Polaris `application.properties`: https://raw.githubusercontent.com/apache/polaris/apache-polaris-1.9.1/runtime/defaults/src/main/resources/application.properties
- Polaris + Trino guide: https://polaris.apache.org/guides/trino/
- Polaris mailing-list thread on `stsUnavailable` vs `SKIP_CREDENTIAL_SUBSCOPING_INDIRECTION`: https://mail-archive.com/dev@polaris.apache.org/msg04486.html
- Trino REST catalog properties: https://trino.io/docs/current/object-storage/metastores.html ; native S3: https://trino.io/docs/current/object-storage/file-system-s3.html
- Iceberg REST/Spark/AWS docs: https://raw.githubusercontent.com/apache/iceberg/main/docs/docs/{rest-catalog,spark-configuration,aws}.md
- DuckDB Iceberg catalogs: https://duckdb.org/docs/2.0/core_extensions/iceberg/catalogs.html
- SeaweedFS wiki: https://github.com/seaweedfs/seaweedfs/wiki/S3-Credentials , https://github.com/seaweedfs/seaweedfs/wiki/Amazon-S3-API
- Doris SeaweedFS path-style note: https://doris.apache.org/docs/3.x/lakehouse/storages/seaweedfs/
