# 0011 Can Polaris vend SeaweedFS STS credentials to Trino, Spark and DuckDB?

Issue #361. Desk research and then a cluster spike, both 2026-12-22.
Versions: Polaris 1.9.1, SeaweedFS 4.57, Trino 484, Spark 4.1.4 with Iceberg 1.12.0, DuckDB 2.0.1.
In the desk sections: **[V]** = read in the source or page cited. **[R]** = a result someone else reported, not reproduced here. **[I]** = inference.

## Answer
**Yes.** Polaris vends SeaweedFS STS credentials, scoped to one table, and Trino, Spark and DuckDB each read and write
with them and with no static S3 key. The deny tests passed. One limit: a CTAS in Trino or Spark that runs longer than the
credential lifetime (default 1 hour) fails.

## Spike results (cluster)
Setup: a throwaway catalog and bucket (`spike_vend`, `spike-vend`); the `lakehouse` catalog was not touched. Trino and the
900 s Polaris were temporary pods, with the Trino coordinator scaled to 0 to fit the core namespace quota. Afterwards the
pods, catalog and bucket were removed and the coordinator scaled back to 1. S3 and STS calls used a stdlib SigV4 client.

### STS and Polaris
- SeaweedFS starts STS with no IAM config file (filer signing key), also after a pod restart; a session issued before the
  restart still worked, still limited.
- Polaris's `AssumeRole` is accepted with no `roleArn`. The session policy is 511 to 685 characters (cap 2048; the longest
  case used a 65 character table name). Lifetime 3600 s. The response has key, secret, token, expiry, a storage credential
  prefixed with the table location and `client.refresh-credentials-endpoint`.
- An existing catalog can be updated in place: `PUT /catalogs/{name}` with `currentEntityVersion`, dropping
  `stsUnavailable` and setting `kmsUnavailable: true`. Before the update, a load that asks for delegation returns 400.

### Deny tests (passed)
- Credentials for `gold.a_table`, pipeline and `data_scientist`: GET, PUT, DELETE, LIST and copy-from on a sibling
  `gold.a_table_x`, another gold table and a silver table return 403. So do listing the bucket, the table path without its
  trailing slash, and the warehouse and landing buckets.
- `data_scientist`: GET and LIST own table allowed, PUT and DELETE 403; loading the silver table or its `/credentials` 403.
- With a hand-written policy also: HEAD, tagging, multipart start, version and upload listing, bucket create, delete and
  policy are denied; bulk delete is checked per key. `..` paths are rejected (400).
- No escalation found: `AssumeRole` from a session, `CreateUser` and `CreateAccessKey` are 403. A malformed or empty policy
  is rejected (400), not widened. `ListBuckets` returns an empty list; `ListAccessKeys` without a user returns 200 and an
  empty list.

### Engines (vended credentials only; Trino and Spark multipart writes included, files up to 30 MB)
| Client | Passed |
|---|---|
| Trino 484 | CTAS (multipart), insert, merge, update, delete, join and insert across two tables, create or replace, rename, `optimize`, `expire_snapshots`, `remove_orphan_files`, `ANALYZE`, drop |
| Spark | CTAS (multipart), append, merge, delete, join with a Trino table, create or replace, `rewrite_data_files`, `rewrite_manifests`, `expire_snapshots`, `remove_orphan_files` (`prefix_listing`, dry run), `DROP ... PURGE` |
| DuckDB 2.0.1 | read Spark and Trino tables, create, insert, large insert, update, delete, CTAS, drop |

DuckDB's `DROP TABLE` left the files in the bucket (it does not ask Polaris to purge [I]).

Settings used: Trino `iceberg.rest-catalog.vended-credentials-enabled=true` and no `s3.aws-*`; Spark
`header.X-Iceberg-Access-Delegation=vended-credentials` and no `s3.access-key-id`/`secret`; DuckDB `ATTACH` without
`ACCESS_DELEGATION_MODE` and no S3 secret.

### Refresh (lifetime set to 900 s)
| Case | Result |
|---|---|
| Vended key used after 960 s, no refresh | 403 `InvalidAccessKeyId` |
| Spark: 960 s insert into an existing table | pass |
| Trino: 979 s insert into an existing table | pass |
| DuckDB: same connection, and an open transaction, idle 960 s, then read and write | pass |
| Trino: 991 s CTAS | **fail** at refresh |
| Spark: 960 s CTAS | **fail** at refresh, table not created |

The cause of both failures: the client refreshes through `.../tables/{table}/credentials`, and Polaris answers 404
`NoSuchTableException` because a CTAS table is not committed yet. A new-table `CREATE OR REPLACE` is staged the same way
[I]. A search found no upstream report of it. Spark also logs `Failed to refresh storage credentials ... Invalid
credentials endpoint: null` during long writes; the insert still succeeded.

So the lifetime bounds how long a CTAS (dbt table models included) may run. The default 1 hour is far above this lab's
runs. `STORAGE_CREDENTIAL_DURATION_SECONDS` raises it (SeaweedFS accepts up to 12 hours [V], not tested).

### Not tested
The Dagster jobs, notebooks, dbt and streaming themselves; the real Trino coordinator with its OAuth and access control; a
single DuckDB statement longer than the lifetime; orphan removal that actually deletes in Spark; a table with
`write.data.path` or `write.metadata.path` set.

## Desk research (before the spike)

### Polaris 1.9.1
- With `stsUnavailable` unset, Polaris calls `AssumeRole` with an inline session policy built from the table's locations and the
  principal's rights (read and list, or write as well) [V].
- `roleArn` is optional: the validator accepts null and passes it through to the STS request [V]. No role, trust policy or
  `externalId` is needed.
- The STS endpoint is `stsEndpoint`, else `endpointInternal`, so the current `http://seaweedfs-s3:8333` is used. The request is
  signed with the pod's `AWS_ACCESS_KEY_ID` pair [V code path, I for the pod].
- The response carries key, secret, token, expiry, endpoint, region and path style, both in `config` and as a storage credential
  whose prefix is the table location [V].
- Default lifetime is 1 hour (`STORAGE_CREDENTIAL_DURATION_SECONDS`) [V]. SeaweedFS accepts 15 minutes to 12 hours [V].
- Enabling STS changes Polaris itself too: its own metadata reads and writes use subscoped credentials [I]. Clients that send no
  delegation header can keep their static key meanwhile, so the switch can be staged [I].
- The open docs PR apache/polaris#6363 describes this setup (no role ARN) and reports writes inside a table location succeeding
  and writes outside it denied on SeaweedFS 4.57 and 4.58 [R]. It was approved, not merged, when read, and is not about 1.9.1.

### SeaweedFS 4.57
- STS is served on the S3 port. With no IAM config file (our case) the IAM manager still loads, because `-s3.iam` defaults to
  true, and the signing key is created and kept on the filer [V]. The 503 "no signing key" failure (seaweedfs#13367) was reported
  on 4.54 to 4.56 [R]; Polaris#6363 says 4.57 needs no key [R]. If loading fails at start-up it is only logged, and STS stays off [V].
- `AssumeRole` without a role ARN gives a session for the caller itself; the caller needs global `sts:AssumeRole`, which the
  current `Admin` identity has [V code, I for our identity].
- Such a session of an admin skips the base policy (`is_admin`) and is limited **only** by the session policy, which is evaluated
  with default deny [V]. A sent policy that was dropped or misread would mean full access: the live deny test is essential.
- Session policies are capped at 2048 characters [V]. A one-location Polaris policy for this repo's longest names is about 700
  [I, hand-built from the builder, not captured].
- Multipart actions are implied by `s3:PutObject` in the engine that evaluates session policies [V]. This was the failure in an
  older Lakekeeper report (seaweedfs discussion #8312) [R].
- Security advisories: GHSA-p983-2j86-34vj (session secret derivable from the token) lists `>= 4.06` with no patched release, but
  4.57 derives the secret with an HMAC of the signing key, the fix it proposes [V]. GHSA-g96f-g546-47xf (`<= 4.47`) and
  GHSA-5vhw-52xr-8x4j (4.06 to 4.48) do not cover 4.57 [V advisory text]. The other advisories were not audited.

### Clients
| Client | What the source shows | To change |
|---|---|---|
| Trino 484 | `iceberg.rest-catalog.vended-credentials-enabled=true` sends the header, uses session-token credentials per table and refreshes them; needs `fs.s3.enabled` [V]. `register_table` is unsupported in this mode [V]; no use of it found in the repo. | Flag on, drop `s3.aws-*`, keep endpoint, region, path style [I] |
| Spark (Iceberg 1.12.0) | `S3FileIO` takes vended credentials and storage credentials, with a refresh provider [V] | Add `header.X-Iceberg-Access-Delegation=vended-credentials`, drop the catalog's `s3.access-key-id`/`secret` [I] |
| DuckDB 2.0.1 | Vended is the default delegation mode; builds a table-scoped secret, takes the token, `http://` endpoint and path style from the response [V] | Drop `ACCESS_DELEGATION_MODE 'none'` and the static secret (`smoke_etl.py`, two notebooks) [I] |

Older duckdb-iceberg reports of a custom endpoint ignored on writes (#594, closed without a linked fix, DuckDB 1.4) [R] make
DuckDB **writes** the client path I trust least.

### Access that is not a table (still needs a static key)
- **Streaming checkpoint: `s3a://<warehouse bucket>/_checkpoints/bronze.clickstream`** (`spark/clickstream.py`). It is Hadoop S3A,
  not a table, so vending does not cover it. Criterion 3 forbids a key that reaches the warehouse bucket, so it has to move to
  another bucket (or the criterion must change) [V code].
- Landing bucket: `ingestion/landing.py`, `ingestion/shop_dlt.py`, `spark/bronze.py` and Spark's global `fs.s3a.*` settings.
- Orphan-file removal already passes `prefix_listing => true` (`spark/maintenance.py`), which lists through the table's `FileIO`
  and so can use vended credentials [V]. Without it, Iceberg lists through Hadoop S3A and would need the static key.
- Today one identity `lab` has `Admin` (`scripts/kube/render.py`). It would have to split into a Polaris identity (admin, held
  only by Polaris and SeaweedFS) and a client identity limited to non-warehouse buckets [I].

### The earlier 403 report
ADR-0003 cites an unresolved 403 report. Research 0002 records it as a CREATE TABLE failure **with** `stsUnavailable`; the lab's
static setup has since worked, and I found nothing linking it to vending [I].

## Recommendation
Go on to the ADR amending ADR-0003:
- Catalog: remove `stsUnavailable`, set `kmsUnavailable: true`; `catalog-init.sh` must update an existing catalog (it treats
  409 as done). No `roleArn` and no SeaweedFS IAM config file.
- Keep the 1 hour lifetime and record the CTAS limit.
- Split the `lab` identity (Polaris keeps admin; clients get no warehouse access) and move the streaming checkpoint out of
  the warehouse bucket (executive decision on #361). The split changes who Polaris signs as, so repeat the deny test on it.

## Sources (read 2026-12-22)
- Polaris tag `apache-polaris-1.9.1`: `AwsCredentialsStorageIntegration.java`, `AwsStorageConfigurationInfo.java`,
  `IcebergCatalogHandler.java`, `DefaultAccessDelegationModeResolver.java`, `FeatureConfiguration.java`
  <https://github.com/apache/polaris/tree/apache-polaris-1.9.1>
- SeaweedFS tag `4.57`: `weed/s3api/s3api_server.go`, `s3api_sts.go`, `auth_signature_v4.go`, `weed/iam/integration/iam_manager.go`,
  `weed/iam/policy/policy_engine.go`, `weed/iam/sts/` <https://github.com/seaweedfs/seaweedfs/tree/4.57>
- Trino tag `484`, `plugin/trino-iceberg/.../catalog/rest/`; Iceberg tag `apache-iceberg-1.12.0`; duckdb-iceberg `f979b5b`
  (pin: <https://github.com/duckdb/duckdb/blob/v2.0.1/.github/config/extensions/iceberg.cmake>)
- <https://github.com/apache/polaris/pull/6363>
- <https://github.com/seaweedfs/seaweedfs/issues/13367>, <https://github.com/seaweedfs/seaweedfs/discussions/8312>
- <https://github.com/OpenLakeForge/openlakeforge/pull/623> (SeaweedFS 4.48 enforcing a Polaris 1.4.0 style session policy, 16 of 16
  cases; Polaris itself not exercised) [R]
- <https://github.com/duckdb/duckdb-iceberg/issues/594>
- <https://github.com/seaweedfs/seaweedfs/security/advisories> (the three GHSA entries above)
