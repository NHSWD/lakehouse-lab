# 0010: Authentication for in-cluster services

Issue #333 (research step). Written 2026-12-22 against `63bed6a`.

## Question
For each service that #333 lists: which authentication options exist at the pinned version, what do the legitimate
clients need, what does it cost, and is there a practical option at all?

## Method and limits
- Repo files and upstream source or docs only. **No cluster or Docker access: nothing was probed, run or measured.**
- **[V]** verified in the repo or in upstream source or docs. **[I]** inference; needs a spike before it is relied on.
- RAM figures are limits or estimates, not measurements. Effort: S = config and one client, M = several clients or a
  new component, L = new component plus certificates or state migration.

## What changed since the sweep (#328)
NetworkPolicies now deny ingress by default ([V] `scripts/kube/network.py`). A pod that is not a listed caller already
cannot connect. Authentication adds protection against a listed caller that should not have full access, and against a
failure of policy enforcement. It adds nothing against a compromised caller that holds the credential anyway (JupyterLab
with Spark Connect, for example). `kubectl port-forward` bypasses NetworkPolicies.

Consequence for the smoke test: a rejection check must run **from a listed caller, without the credential**. From any
other pod the connection times out in the network, and the check would pass without any authentication.

## Summary
| Service | Recommendation | Effort | Added RAM | Decision issue |
|---|---|---|---|---|
| Spark Connect 15002 | built-in pre-shared token, sent as a header | S | 0 | no (spike first) |
| Spark UI 4040 | remove it from the NetworkPolicy allow list | S | 0 | **yes** |
| SeaweedFS 9333, 8080, 8888 | JWT signing keys and a master/volume IP white list | S-M | 0 | no; residual gRPC noted |
| OpenSearch 9200 | loopback bind plus basic-auth proxy sidecar | M | about 32 MiB, taken from OpenSearch | only if it does not fit |
| Redpanda 9092, 9644 | SASL/SCRAM and admin API auth | M | 0 | no |
| Dagster webserver 3000 | proxy sidecar, webserver on loopback | M | 64 MiB limit in `etl` | no |
| Trino without `governance` | accept | - (M-L to fix) | 0 | **yes** |

## Spark Connect 15002 (4.1.4)
Listed callers: `dagster-daemon`, `jupyterlab`.
- [V] The server has a pre-shared token (since 4.0): env `SPARK_CONNECT_AUTHENTICATE_TOKEN` or conf
  `spark.connect.authenticate.token`. It requires the gRPC header `Authorization: Bearer <token>`.
- [V] **Trap:** the PySpark client switches to TLS whenever it has a token (URL `token=` or the same env variable) and
  the host is not `localhost`. The server builds a plain Netty server with no TLS setting, so the documented way fails
  across pods.
- [V, source reading] Other URL parameters become gRPC headers, so
  `sc://spark:15002/;authorization=Bearer%20<token>` sends the header over plaintext without code changes. The token
  must contain no `=` or `;` (use hex). [I] Not run; spike this first.
- Clients: in the two client pods set `SPARK_REMOTE` from a `secretKeyRef` variable with `$(VAR)` expansion (today it is
  in the shared ConfigMap). Do **not** name that variable `SPARK_CONNECT_AUTHENTICATE_TOKEN`. The notebook,
  `spark/*.py` and smoke code use `SPARK_REMOTE` already.
- Traffic stays plaintext, as today.
- Fallback if the spike fails: a TLS-terminating proxy sidecar plus `use_ssl` and a CA bundle in both clients (M).

## Spark UI 4040
Listed callers: `dagster-daemon` and `jupyterlab`, only for their `wait-spark` init containers ([V]).
- [V] No login is built in. `spark.ui.filters=org.apache.spark.ui.JWSFilter` requires a signed JWT in the
  `Authorization` header.
- [I] That filter would also break the browser view through `make forward` (a browser sends no such header), and the
  readiness probe, the init containers and the smoke check would each need a token.
- Recommendation: make the init containers wait on TCP 15002 and drop 4040 from the allow list. Other pods are then
  blocked, the host keeps the UI. This is network blocking, not authentication, so the executive has to accept it as
  meeting #333.

## SeaweedFS master, volume, filer (4.57, chart 4.58.0)
Listed callers: only the two Polaris Jobs on 9333 (`/cluster/status`) and Prometheus on the metrics port. Nobody calls
8080 or 8888 from another pod ([V]).
- [V] The chart creates and mounts `security.toml` without mTLS when `global.seaweedfs.securityConfig.jwtSigning` has
  `volumeWrite`, `volumeRead`, `filerWrite`, `filerRead`. It generates the keys and keeps them across upgrades with
  `lookup`, so nothing goes into `.env` or git.
- [V] With filer keys, filer HTTP reads and writes need a JWT. The master has no JWT login: its admin routes (for
  example `/col/delete`) need `-whiteList` (`allInOne.whiteList: "127.0.0.1,${POD_IP}"`). Status routes stay open, so
  the chart probes and init containers keep working.
- Clients: S3 users (Trino, Polaris, Spark, Dagster, JupyterLab) are unchanged. [I] The in-process S3 gateway reads the
  same keys; prove a write and a read in a spike. [I] The filer UI through `make forward` stops working.
- [I] gRPC ports (filer 18888, master 19333 and others) stay unauthenticated; only NetworkPolicy covers them. mTLS needs
  `enableSecurity` with cert-manager certificates, which is not worth it here. Record this residual in the ADR.
- Rejected: binding everything but S3 to loopback. The chart probes use master 9333 over the pod IP, and changing `-ip`
  on an existing volume is untested.

## OpenSearch 9200 (3.4.0, chart 3.11.0)
Only listed caller: `openmetadata` ([V]); the smoke test also queries from that pod.
- Option A, security plugin. [V] Transport TLS is mandatory once the plugin is on (the plugin source throws otherwise).
  [I] It needs a per-install certificate, a bcrypt admin user and security index initialisation; the demo installer's
  certificates are public. Plugin heap inside the 1280 MiB limit is unmeasured. No new container. Effort L.
- Option B, sidecar: nginx with basic auth on 9200, OpenSearch HTTP and transport on loopback (single node).
  OpenMetadata sets `elasticsearch.auth` (username, password from a Secret). Effort M.
- Recommendation: B, the same component as for Dagster. `governance` has no spare quota ([V] `deploy/budgets.toml`), so
  take the sidecar's request and limit (about 32 MiB) out of OpenSearch's. If OpenSearch then fails, raise a decision.

## Redpanda 9092 and 9644 (v26.3.2)
Listed callers: `dagster-daemon`, `spark` (9092), `clickstream-producer` ([V]).
- [V, docs] SCRAM with `enable_sasl`; admin API basic auth with `admin_api_require_auth` (default off);
  `RP_BOOTSTRAP_USER=user:password:mechanism` creates the first user when the cluster first starts. The licensing page
  lists OIDC and Kerberos as enterprise, not SCRAM. [I] The authentication page marks the `http_authentication` property
  as enterprise; leave it at its default and confirm that basic auth then works without a licence.
- Clients: `ingestion/clickstream.py` (confluent-kafka `security.protocol=SASL_PLAINTEXT`), `spark/clickstream.py`
  (`kafka.sasl.jaas.config` options, redacted), `rpk` calls in the smoke test.
- [I] An existing data volume does not get the bootstrap user. Create it with an idempotent step, or document that the
  topic volume must be recreated (the data is generated).
- [I] Check that `/v1/status/ready` (probes and init containers) stays open with admin auth on.
- HTTP proxy 8082 and schema registry 8081 are not covered by these two settings. No policy row allows them; disable
  them if the dev-container mode permits.

## Dagster webserver 3000 (1.13.33)
Listed callers: `oauth2-proxy-dagster`, `dagster-exporter`, `openmetadata-ingestion` ([V]).
- [V] The open-source webserver has `--read-only` but no login option in its CLI. Community answers say to use a proxy.
  Read-only would break launching runs and still allows reading.
- Proxy sidecar (nginx, pinned by digest): webserver on `127.0.0.1:3001`, proxy on 3000. Accept basic auth or the header
  `Dagster-Cloud-Api-Token`; leave `/server_info` open for the readiness probe; pass websockets.
- Clients: [V] OpenMetadata 2.1.1 sends `Dagster-Cloud-Api-Token` when the connection has `token`, so
  `governance/ingest.py` only adds it. `orchestration/exporter.py` adds a header. [I] oauth2-proxy can send basic auth
  upstream (`--basic-auth-password`). [I] Allowing loopback in the proxy (`satisfy any`) keeps `make forward`, smoke and
  demos unchanged, because port-forward connects from inside the pod.
- RAM: 64 MiB limit and 32 MiB request. [V] `etl` limits leave about 190 MiB of the 7 GiB quota (with the optional
  producer Job), requests about 200 MiB.
- `scripts/kube` and the library chart have no extra-container support yet (`_workload.tpl`).
- Not in #333 but the same class: the code server gRPC 4000 is unauthenticated; only the webserver is allowed to call it.

## Trino without `governance` (484)
Callers without `governance`: `dagster-daemon`, `jupyterlab`, `cube`, and `obs` scrapers when installed.
- [V] With `governance`, plain HTTP is refused (403) and HTTPS needs a token: Trino turns
  `allow-insecure-over-http` off itself when a real authentication type is set, and the smoke test asserts it. Nothing
  to do there.
- [V] Without it, `config.none.properties` and `allow-all` accept any `X-Trino-User`.
- [V] Option: `PASSWORD` with the file authenticator (PBKDF2 or bcrypt). It requires TLS and a shared secret. Every
  client would need a third login mode besides "none" and OAuth2: `trino_auth.py`, the dbt profile, Cube, the notebook,
  Prometheus and the exporter, smoke and demo scripts. No RAM cost. Effort M-L.
- Recommendation: **accept, through a decision issue.** The callers that can reach it would all hold the password, and
  there are no identities or rules to protect in this mode. If rejected, use the file authenticator.

## Credentials
New values (`SPARK_CONNECT_TOKEN`, a Dagster proxy password, a Redpanda user password, an OpenSearch proxy password) come
from `scripts/gen_env.py`, and `scripts/kube/scoping.py` gives each to the server and its listed clients only. SeaweedFS
keys come from the chart. An existing `.env` needs the new values added; the implementer must check that path.

## Proposed PR split
Run one after another: they share `network.py`, `scoping.py`, `smoke/security.py` and the ADR. Each PR records the probe
result before the change (from a listed caller), adds its rejection check, and passes smoke with all profiles.
1. **Spark** (spike the header URL first): token, UI off the allow list, ADR for the whole approach. Highest gain: it
   runs submitted code with the S3 key and pipeline secret.
2. **SeaweedFS**: values only, plus the check.
3. **Dagster**: sidecar support in the library chart, proxy, three clients.
4. **OpenSearch**: reuses the proxy.
5. **Redpanda**: independent of 3 and 4; last because of the existing-volume question.

Open the decision issue (Trino without `governance`, Spark UI) before PR 1. #333 closes after PR 5 and that answer.

## Docs and code that disagree
- `deploy/ports.toml` says 8090 stays plain HTTP "until Trino OAuth2 lands"; OAuth2 has landed, and with it plain HTTP
  refuses queries.
- `deploy/config/seaweedfs/entrypoint.sh` is not referenced by the chart values or `scripts/kube/` (it looks like a
  Compose leftover). Changing it would not change the cluster.

## Open unknowns
- Whether the header URL works with `pyspark-client` 4.1.4 for every call (execute, reattach, artifacts).
- SeaweedFS S3 behaviour with all four JWT keys, on an existing volume.
- OpenSearch memory with its limit reduced, and OpenMetadata basic auth over plain HTTP.
- Redpanda `configuration.cc` was read on branch `dev`, not the pinned tag; the auth docs are "current", not 26.3.

## Sources (read 2026-12-22)
- Repo at `63bed6a`.
- Spark `v4.1.4`: `Connect.scala`, `SparkConnectService.scala`, `PreSharedKeyAuthenticationInterceptor.scala`,
  `python/pyspark/sql/connect/client/core.py`, `JWSFilter.scala`, `docs/security.md`
  (<https://github.com/apache/spark/tree/v4.1.4>).
- SeaweedFS `4.57` `weed/command/`, `weed/server/`, `weed/security/`; chart templates and values at `4.58`
  (<https://github.com/seaweedfs/seaweedfs>).
- Trino `484` `AuthenticationFilter.java`, `SecurityConfig.java`, `ServerSecurityModule.java`;
  <https://trino.io/docs/484/security/password-file.html>.
- OpenSearch security `3.4.0.0` `OpenSearchSecurityPlugin.java` (<https://github.com/opensearch-project/security>).
- Redpanda: <https://docs.redpanda.com/streaming/current/manage/security/authentication/>,
  <https://docs.redpanda.com/streaming/current/reference/environment-variables/>,
  <https://docs.redpanda.com/streaming/current/get-started/licensing/overview/>.
- Dagster `1.13.33` `dagster_webserver/cli.py`; <https://discuss.dagster.io/t/16632910/how-are-teams-securing-the-web-ui-when-using-open-source> (search result only).
- OpenMetadata `2.1.1-release` `ingestion/.../pipeline/dagster/client.py` and `dagsterConnection.json`.
