# 0004 - M3 governance

Date: 2026-12-15. Author: researcher. Issue: #143 (R3). Input for A3 (ADR-0006, ADR-0002 amendment).
**[V]** verified in the spike below or from a primary source today; **[I]** inference; **[U]** open or unmeasured.

## Question
Can the M3 identity, authorization, metadata, lineage, DQ and audit choices in `docs/milestones/M3.md` be built on the M2 stack
within the 4 GiB metadata cap and arm64 images, and what should ADR-0006 pick?

## Method
Throwaway containers on the M1 Max (Compose project `omspike`, own Postgres, no `lakehouse` volumes touched, stack lock held,
all removed afterwards). Real M2 Trino (catalog `lakehouse`) and the Dagster webserver were read-only ingestion sources. Memory is
cgroup `anon` (resident, no page cache) and `memory.peak` of each container. Probe scripts were not committed.

## Summary
| Topic | Recommendation | Fallback |
|---|---|---|
| Metadata platform | OpenMetadata 2.1.1 + OpenSearch 3.4.0, server on the core Postgres (about 2.1 GiB resident, 3 GiB limits) | DataHub (does not fit, see 1) |
| IdP | Keycloak 26.8.3, `start`, 1 GiB limit | `start-dev` is not a saving |
| SSO proxy | oauth2-proxy v7.15.6, 64 MiB limit | none needed |
| Trino auth | `oauth2` (browser + bearer JWT) over HTTPS, `principal-field=preferred_username` | `oauth2,jwt` with a JWKS key file |
| Trino authz | file access control: masks, filters, impersonation (all tested) | per-persona `user` regexes instead of groups |
| Polaris | native principals 1:1 with personas | `mixed` OIDC mode (docs only, untested) |
| Lineage | dbt manifest + Dagster connector + Trino metadata; skip Spark OpenLineage | Trino OpenLineage listener |
| Audit | Trino `http` event listener to a small writer, key on `principal` | `kafka` listener into Redpanda |
| DQ | no new tool; dbt contracts + blocking Dagster asset checks | none |

## 1. OpenMetadata vs DataHub under 4 GiB (ADR-0002 s3)
**OpenMetadata, measured [V].** Images `openmetadata/server:2.1.1` (index digest
`sha256:ea4869d6f36129ede1d33f2090c011bd436181718d70e8bbc061c075dd61d0bc`, amd64 + arm64) and
`opensearchproject/opensearch:3.4.0` (`sha256:1647ce2e07371f1ac8bbad28890a64ef77c5a694a61f656120f0ace09e66bf48`, multi-arch).
Its own compose file for 2.1.1 pairs the server with OpenSearch 3.4.0 or Elasticsearch 9.3.0 and a SQL database; Postgres is supported.
Settings: server `-Xmx768m -Xms384m`, OpenSearch `-Xms512m -Xmx512m`, `DISABLE_SECURITY_PLUGIN=true`, single node.
After a migrate run, boot, and the three ingestions below:

| Container | Resident (anon) | Peak | Limit used |
|---|---|---|---|
| openmetadata server | 1115 MiB | 1132 MiB | 1536 MiB |
| opensearch | 964 MiB | 993 MiB | 1024 MiB (at the limit) |
| postgres (own, shared with Keycloak) | 64 MiB | 204 MiB incl. cache | 256 MiB |

Resident total about 2.1 GiB. Proposed limits: server 1536 MiB, OpenSearch 1280 MiB (peak sat at the 1 GiB limit; give heap
room), database in the **core Postgres** (a new `openmetadata_db`; the migration job is a one-shot with the server's image,
1 GiB, exits). The server and OpenSearch limits sum to 2.8 GiB, leaving 1.2 GiB under the 4 GiB cap (the database is in core Postgres, so it is not counted here; this is the one spare-room figure, see section 8). The ingestion
CLI is **not** part of that: a one-off container (`openmetadata-ingestion[trino,dbt,dagster]==2.1.1.0`) peaked at 944 MiB and
runs only when Dagster or `make` triggers it [I: run it inside the existing Dagster image or a 1 GiB one-shot]. Its pip install
is large; pin and hash it. Startup to API ready took about 1.5 min [V]. [U] OpenSearch heap 256-384m (not tried), idle
growth over days, memory with many more tables than 17.

**DataHub, not measured [U].** Latest release v1.10.0 (GitHub, today); PyPI `acryl-datahub` 1.9.0.5. Its quickstart lists
MySQL, OpenSearch, a Kafka broker, system-update (one-shot), GMS, frontend and actions, and states "tested ... 2 CPUs, 8GB RAM,
2GB swap" (docs.datahub.com/docs/quickstart; the page does not mention arm64). Seven long-running JVM/Python services with its own
Kafka cannot reach 4 GiB [I] and it would add a second broker next to Redpanda. **Rejected on RAM grounds, from upstream sizing.**
- **Recommendation: OpenMetadata 2.1.1.** Fallback: none inside the cap; if OpenMetadata overshoots, drop its search heap first,
  then move ingestion to on-demand and stop the server between demos.

**Findings on what OpenMetadata ingests from this repo [V]:**
- **Trino**: `type: Trino`, `hostPort: trino:8080`, catalog `lakehouse`: 22 records, 0 errors, 5 s. Needs TLS and a bot token
  once Trino moves to HTTPS (see 3).
- **dbt** (local `manifest.json`, no `catalog.json`/`run_results.json`): descriptions and 7 lineage edges over 8 nodes for
  `gold.fct_order_items` landed, 0 errors. The config path must point at a directory whose file is literally `manifest.json`.
- **PII**: dbt column `meta: {pii: true}` is **ignored**. Changing the manifest to `tags: [pii]` on those columns produced the
  classification tag `dbtTags.pii` on `silver.customers.name/email/phone/...`. Recommend G2 add `tags: [pii]` beside `meta`
  in the schema YAML (Trino masks can still key off the same list), or post-map `meta` via the REST API. OpenMetadata also has a
  built-in `PII` classification (`Sensitive`/`NonSensitive`) [V]; mapping onto it is [U].
- **Dagster**: `type: Dagster`, `host: http://dagster-webserver:3000` needs the `dagster` extra: 6 pipelines with their tasks
  (5, 1, 10, 1, 9, 3), 0 errors. This gives pipeline objects, not table lineage; the dbt source supplies table lineage.
- Default admin login (basic auth) works; OpenMetadata SSO with Keycloak is configurable by `AUTHENTICATION_PROVIDER=custom-oidc` etc.
  (variables seen in the quickstart compose) but was **not tested** [U]. Fallback: keep OpenMetadata on basic auth for M3.

## 2. Keycloak and oauth2-proxy
- **Keycloak** `quay.io/keycloak/keycloak:26.8.3` [V]: index digest
  `sha256:d4b6ba7b426d96b94d4b47d631d6eaa435c86a4857785491522aec92c51bc222`, linux/arm64 + amd64, 475 MB. Run with
  `start` against Postgres (`KC_DB=postgres`, own database), `KC_HTTP_ENABLED=true`, `KC_HEALTH_ENABLED=true`.
  Measured: 551 MiB resident, **peak 779-816 MiB** (the peak is the first start, which builds and migrates). Recommend `mem_limit` 1 GiB
  (JVM defaults to a share of the limit; set `JAVA_OPTS_KC_HEAP=-Xmx640m` [I]). Better: a Dockerfile that runs `kc.sh build` so
  start is `start --optimized` and the first-start peak drops [I, not tried].
- Health [V]: `GET :9000/health/ready` (management port, not 8080) returns `UP`. `which` is absent in the image and `curl` was
  not found, so P4 must find a working in-container check (for example `bash` `/dev/tcp`, if bash exists) or probe from a sidecar [U].
- **Issuer consistency [V partly]:** tokens carry the `iss` Keycloak was configured with (`KC_HOSTNAME=http://kc:8080` in the
  spike). The browser and Trino must use the same issuer URL, so P4 needs one hostname resolvable from the host browser and from
  containers (a Compose alias plus an `/etc/hosts` line for `127.0.0.1`) [I]. Realm creation, four test users, a confidential client
  with password and client-credentials grants worked through the admin API [V]; realm-as-code is `--import-realm` [I, not tried].
- **oauth2-proxy** `quay.io/oauth2-proxy/oauth2-proxy:v7.15.6` [V]: index digest
  `sha256:c3415e8660af553f5e18f5d90db050614c02493c0ac6260ac59442f6d9b12048`, arm64 + amd64, 43 MB, static Go binary. Measured
  [V] with a dummy OIDC config under a 64 MiB limit: 9.5 MiB after 8 requests, no OOM kill, so the **64 MiB limit** holds (real
  sessions and websocket proxying are untested [U]). It needs `--provider=keycloak-oidc`,
  a cookie secret and the same issuer; Dagster and Jupyter keep their direct ports (ADR-0002 s2).
- Keycloak's own database does not use the OpenMetadata one; both live in the core Postgres (about +50 MiB) [I].
- **Recommendation:** the above. Fallback: if Keycloak 1 GiB is too tight, `mem_limit` 768m with `--optimized` [U].

## 3. Trino 484: OAuth2, TLS, file access control (all [V] against a Keycloak 26.8.3 realm)
Setup: `trinodb/trino:484` (the repo's digest), HTTPS on 8443 with a self-signed PEM, `http-server.authentication.type=oauth2`,
`issuer=http://kc:8080/realms/lakehouse`, `principal-field=preferred_username`, `additional-audiences=account`,
`internal-communication.shared-secret`, file access control. Memory: **peak 847 MiB** on a tiny `memory` catalog with
`-Xmx768m` (the M2 Trino measured 1.1 GiB, so the TLS and auth layers add no material cost).
1. **HTTP issuer accepted; bearer tokens work for non-browser clients.** `trino` Python client with
   `JWTAuthentication(access_token)` authenticated through the `oauth2` authenticator, wrong tokens returned `401 Invalid
   credentials`. Docs: client-credentials flow is also documented for non-interactive clients. The docs page does **not** document
   `groups-field`; do not plan on groups from the token. Match by `user`.
2. **Gotchas found.**
   - A single-node coordinator with HTTPS only fails with `internalUri is null` until `internal-communication.https.required=true`
     is set (plus keystore/truststore paths).
   - Then queries fail with `TOO_MANY_REQUESTS_FAILED` unless `node.internal-address` matches a SAN in the certificate
     (`localhost` worked). The generated certificate must list `localhost`, `127.0.0.1`, the Compose service name and the internal
     address.
   - Keycloak access tokens have `aud=account`; Trino needs `additional-audiences=account` or an audience mapper on the client.
   - `schemas` rules take `owner: true`, not `allow`.
   - **A mask expression must have the column's exact type**: a `varchar(9)` literal column rejected a plain mask
     (`TYPE_MISMATCH`). With unbounded `varchar` (Iceberg strings) it worked. Cast expressions in `rules.json`.
3. **Masks, filters, hashing [V]** on a table with `name`, `email`, `country`:
   `data_engineer` sees raw rows; `analyst` sees `***@x.io` (`regexp_replace(email,'^[^@]+','***')`); `regional_analyst` sees only
   `country='DE'` rows with `email` = `'***'` and `name` = `to_hex(sha256(to_utf8(name)))` (upper-case hex; use the same
   expression on joins). Rules are first-match-wins, `user`/`catalog`/`table` are regexes, and a persona with no matching table rule
   gets `Access Denied`.
4. **Impersonation [V]:** rule `{"original_user":"ai-agent","new_user":"analyst"}`. `ai-agent` running as `analyst` saw the masked
   rows; as `data_engineer` it was `Access Denied: User ai-agent cannot impersonate user data_engineer`; `analyst` impersonating
   anyone is denied; `ai-agent` as itself has no table privileges (denied). In `ai-agent` impersonation the Python client's `user=`
   sets the header; the token is the agent's.
- **Recommendation:** as tested. Fallback for browser logins: the Trino UI and clients use the authorization-code flow
  (callback `https://<host>/oauth2/callback`, redirect URI must be registered) [docs, browser flow not tested headlessly [U]].
  Service accounts (dbt, Dagster, notebooks): client-credentials client per service, `principal-field` then yields the
  service-account name (Keycloak default `service-account-<client>`; set a mapper for a stable name) [I].

## 4. Polaris 1.9.1 external IdP
[V, docs 1.9.1 `managing-security/external-idp`] Supported: `polaris.authentication.type` = `internal` (default), `external`
(internal token endpoint returns 501) or `mixed` (internal first, then OIDC), via Quarkus OIDC (`quarkus.oidc.auth-server-url`,
`client-id`). Principals come from `polaris.oidc.principal-mapper.name-claim-path` (for example `preferred_username`), roles from
`quarkus.oidc.roles.role-claim-path` and `polaris.oidc.principal-roles-mapper.*`. By default the named principal must already exist in
Polaris; "external principals" (`credential-mode=external`) skip that but **require a non-default authorizer such as OPA**, and
the service refuses to start otherwise. Not tested here [U].
- **Fit for M3:** the demo needs "Polaris denies a persona's direct table load outside its grants" and non-engineering personas
  have no Polaris credentials (M3 decision). That is satisfied by native principals and roles: `data_engineer` and, for the
  denial demo, one more principal (for example `data_scientist`) with a catalog role limited to `gold`; Trino keeps one service
  credential. External IdP would add OIDC tenant config, a second token flow in Trino/Spark/DuckDB and, for new principals, a
  non-default authorizer, for no extra demo value.
- **Recommendation: native principals mapped 1:1 to personas** (extend `deploy/compose/polaris/bootstrap.sh`), documented as a
  known limit. **Fallback / follow-up:** `mixed` mode with Keycloak tokens and pre-created same-name principals (no OPA needed
  because principals exist); not verified, so spike it before ADR-0006 promises it.

## 5. Lineage connectors
| Source | Result | Status |
|---|---|---|
| dbt | manifest ingestion: 7 edges over 8 nodes to `fct_order_items` | [V] |
| Dagster | connector lists jobs/tasks, no table edges | [V] |
| Trino | table and column metadata yes; query-log lineage in OpenMetadata is a separate workflow reading Trino query history (needs a Trino account that sees all queries) | [U, not run] |
| Trino OpenLineage listener | `event-listener.name=openlineage` exists in 484 docs; OpenMetadata reads OpenLineage only from a Kafka topic | [U] |
| Spark OpenLineage | `io.openlineage:openlineage-spark_2.13` 1.56.0 on Maven Central; needs a listener on the Spark Connect server (JAR, `spark.extraListeners`) | [U] |

- **Recommendation:** dbt manifest (silver-to-gold edges and PII tags) + Dagster pipelines + Trino metadata. That meets "lineage
  from landing to gold" through dbt sources (landing/bronze appear as dbt `source`s) [I: check the M2 manifest has the bronze edge
  before promising it]. Skip Spark OpenLineage (the issue says "if cheap": it is a new JAR, a Kafka topic and broker routing, so not cheap).
- **Fallback:** Trino OpenLineage listener posting to the Redpanda broker and the OpenMetadata OpenLineage source.

## 6. Trino event listeners for the audit table
Trino 484 ships `http`, `kafka`, `mysql` and `openlineage` listeners (docs, `admin/event-listeners-*`). Tested the `http` listener
(`log-completed=true`, `connect-ingest-uri`) against a stub receiver [V]. Completed events include:
- `context.user` = the effective (impersonated) user, `context.principal` = the **authenticated identity**,
  `context.originalUser` = the effective user too. For `ai-agent` as `analyst`: `user=analyst`, `principal=ai-agent`.
  **Use `principal` for the real caller and `user` for the persona**; do not use `originalUser`.
- `metadata.tables[]` with `filters` (the row-filter expression) and `columns[].mask` (the mask expression): this answers
  "masked or filtered" directly, no join to `rules.json` needed.
- `ioMetadata.inputs[]` with table and column list (columns the mask hid are absent when the persona was denied them).
- Failed and denied queries also arrive (`queryState=FAILED`, empty inputs). Query text is in `metadata.query`.
- **MySQL listener** stores into MySQL only (a new engine); the repo has Postgres. **Recommendation: `http` listener to a small
  writer service that inserts into an Iceberg `audit` table through Trino or Spark** (one 64-128 MiB container, or a Dagster
  sensor) [I]; Keycloak login events go through the realm's event listener or admin API. **Fallback:** `kafka` listener into
  Redpanda and a Dagster/Spark job that lands it in `audit` (no new container; Spark Structured Streaming from M2 reuses the path).
  The `auditor` read grant is a `rules.json` entry on `audit`.
- [U] event listener failure behaviour (a down receiver should not fail queries; not tested), HTTP listener auth headers.

## 7. DQ tool gap check
- dbt contracts on Trino (dbt-trino 1.12.0 in the Dagster image) [V]: `not_null` is `ENFORCED`; `check`, `unique`, `primary_key`
  and `foreign_key` are `NOT_SUPPORTED`. Contract enforcement therefore checks column names and data types, not value rules;
  use dbt tests (`unique`, `not_null`, `accepted_values`) for the rest.
- Dagster 1.13.33: `@asset_check` accepts `blocking=True` [V], so a failing check stops downstream materialization. dagster-dbt
  0.29.33 is installed; surfacing dbt tests as blocking checks was not run [U].
- **Gap: none for the demo.** No new DQ tool. Fallback if a rule needs something dbt cannot do: a Dagster asset check in Python.
  Open: bronze "contract YAML" has no parser yet; a small `jsonschema`/pydantic check is the plan, not a new tool.

## 8. RAM consequence for A3
| Item | Limit proposed | Basis |
|---|---|---|
| Keycloak | 1024 MiB | measured peak 779-816 |
| OpenMetadata server | 1536 MiB | measured 1132 peak |
| OpenSearch | 1280 MiB | measured 993 peak at a 1024 limit |
| OpenMetadata migrate (one-shot) | 1024 MiB, exits | not separately measured [U] |
| oauth2-proxy | 64 MiB | measured 9.5 MiB idle-ish [V] |
| Audit writer | 128 MiB | estimate [U]; the component does not exist yet, G3 measures it |
| Sum (running) | about 3.9 GiB (1024+1536+1280+64+128 MiB) | before the one-shot |

Metadata platform alone (server + OpenSearch) = 2.8 GiB of limits, under the 4 GiB cap with 1.2 GiB spare. The one-shot migrate
job exits and is excluded from the running sum [I] (`polaris-bootstrap` at 512m is the precedent). The `governance` profile
(Keycloak + metadata + proxy + writer) is about 3.9 GiB of limits, well under the 6 GiB budget [I].

## Open unknowns
- OpenMetadata and Keycloak SSO; OpenSearch with a smaller heap; Keycloak `--optimized` footprint and a working health check.
- Browser authorization-code flow end to end (needs a headed browser); `oauth2-proxy` behind Dagster/Jupyter with websocket paths.
- Polaris `mixed` mode with Keycloak; Spark OpenLineage; Trino query-log lineage; event listener failure behaviour.

## Sources (accessed 2026-12-15)
- Trino 484: <https://trino.io/docs/current/security/oauth2.html>, <https://trino.io/docs/current/security/file-system-access-control.html>,
  `docs/src/main/sphinx/admin/event-listeners-{http,kafka,mysql,openlineage}.md` and SPI `QueryContext`, `TableInfo`, `ColumnInfo`
  at tag 484 (github.com/trinodb/trino)
- Polaris 1.9.1: <https://polaris.apache.org/releases/1.9.1/managing-security/external-idp/>
- OpenMetadata 2.1.1: `docker/docker-compose-quickstart/docker-compose.yml` at tag `2.1.1-release`; Docker Hub tags
  `openmetadata/server`, `openmetadata/ingestion`; PyPI `openmetadata-ingestion` 2.1.1.0
- DataHub: <https://docs.datahub.com/docs/quickstart>; GitHub release v1.10.0; PyPI `acryl-datahub`
- Keycloak 26.8.3 and oauth2-proxy v7.15.6: quay.io tag APIs; digests from `docker buildx imagetools inspect`
- Maven Central `io.openlineage:openlineage-spark_2.13` 1.56.0
