# 0011 Can Polaris vend SeaweedFS STS credentials to Trino, Spark and DuckDB?

Issue #361. Desk research only, 2026-12-22: nothing was run against the cluster, Docker or any server.
Versions read: Polaris 1.9.1, SeaweedFS 4.57, Trino 484, Iceberg 1.12.0, duckdb-iceberg `f979b5b` (the commit DuckDB 2.0.1 pins).
**[V]** = read in the source or page cited. **[R]** = a result someone else reported, not reproduced here. **[I]** = inference.

## Answer
Nothing found rules it out. The pieces fit in source, and others report Polaris vending working against SeaweedFS 4.57
[R]. No report covers Polaris 1.9.1 with Trino, Spark and DuckDB together, so the spike is still needed.
Go on to the spike. One part of the repo conflicts with acceptance criterion 3 whatever the spike shows (the streaming checkpoint,
below).

## Findings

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

## Only the spike can settle
1. SeaweedFS in our all-in-one pod starts STS (no "Failed to load IAM configuration" in the log), also after a restart.
2. Polaris 1.9.1's real `AssumeRole` call is accepted (signing, form encoding, session name), and the policy fits the cap.
3. **Deny test:** credentials vended for one gold table cannot GET, PUT, DELETE or list another table's files, and cannot list the
   bucket; `data_scientist` gets read only.
4. Write paths per engine: Trino CTAS, merge, drop, `optimize` (as dbt and maintenance use them); Spark append, rewrite, expire,
   orphan removal with multipart and bulk delete; DuckDB read, then create and insert.
5. Listing with the policy's `s3:prefix` condition (`<table path>/*`): a client listing without the trailing slash is denied.
6. Refresh in a run longer than the lifetime (set it to 900 s): Trino, Spark, DuckDB.
7. An existing catalog: `catalog-init.sh` treats 409 as done, so `stsUnavailable` needs a catalog update or a reset.

Cheapest order: 1 to 3 with `curl` and an S3 client before touching any engine. If 3 fails, stop and go to the executive.

## Recommendation
Run the spike with no `roleArn`, no SeaweedFS IAM config file, `stsUnavailable` removed and `kmsUnavailable: true` (no KMS here;
[I] not required without an account ID). If STS does not load, try an IAM config holding only `sts.signingKey`, and recheck
authentication behaviour, since a config file changes it [V]. Plan the checkpoint move and the identity split in the ADR.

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
