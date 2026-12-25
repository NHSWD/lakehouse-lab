# ADR-0013: Authentication for in-cluster services

- Status: accepted
- Date: 2026-12-22
- Issue: #333 (parts #346 to #350), decision #341
- Research: `docs/research/0010-in-cluster-auth.md`

## Context
NetworkPolicies already deny ingress by default (#328), but several services answered any request from a listed caller.
Authentication covers a listed caller that should not have full access and a failure of policy enforcement. It does not
cover a compromised caller that holds the credential.

## Decision
| Service | Approach | Part |
|---|---|---|
| Spark Connect 15002 | built-in pre-shared token, sent as a header parameter of `SPARK_REMOTE` | #346 |
| Spark UI 4040 | no pod may reach it; `make forward` still does (#341, option a) | #346 |
| SeaweedFS master, volume, filer | JWT signing keys from the chart and a master/volume IP white list | #347 |
| Dagster webserver 3000 | proxy sidecar with a login, webserver on loopback | #348 |
| OpenSearch 9200 | proxy sidecar with basic auth, OpenSearch on loopback | #349 |
| Redpanda 9092, 9644 | SASL/SCRAM and admin API login | #350 |
| Trino without `governance` | removed: `governance` is always installed with `etl` (#341, #342, #345) | done |

Rules for every part:
- Credentials are generated per install (`scripts/gen_env.py`, or the chart), none in git, and only the server and its
  listed clients get them (`scripts/kube/scoping.py`).
- `make smoke` checks the rejection from a listed caller without the credential. From any other pod the network drops
  the connection, and the check would pass without any authentication.

### Spark Connect
- `SPARK_CONNECT_TOKEN` is generated into `.env` (also into an existing one). The server reads it as
  `SPARK_CONNECT_AUTHENTICATE_TOKEN`.
- The two client pods set `SPARK_REMOTE=sc://spark:15002/;authorization=Bearer%20<token>`. The documented client way
  (`token=` or `SPARK_CONNECT_AUTHENTICATE_TOKEN`) switches the Python client to TLS for every host but `localhost`, and
  the server has no TLS. The token must therefore be hex: `;` and `=` separate URL parameters.
- Spiked on 4.1.4 before the change: queries, a 2 million row collect, an added artifact, a query that ran for 150 s
  and a streaming query worked with the header; no token and a wrong token got `UNAUTHENTICATED`.
- Init containers that waited for the UI now wait for TCP 15002.

### SeaweedFS
- The chart generates four JWT keys (volume and filer, read and write) into the `seaweedfs-security-config` Secret and
  reads them back with `lookup`, so an upgrade keeps them. Nothing goes into `.env`. The S3 gateway runs in the same
  process and uses the same keys; S3 clients are unchanged.
- The master has no JWT login. `-whiteList` limits its admin routes, and the volume server's admin and write routes, to
  the pod itself; that includes `/dir/status` and `/vol/status`. `/cluster/status`, which the probes and init containers
  use, the health routes and the master's status page at `/` stay open, also to listed callers.
- Before the change, a pod taken for `polaris-catalog-init` got a file id from `/dir/assign`, and inside the SeaweedFS
  pod the filer answered reads and deletes and the volume server accepted a write, all without a login.
- The filer pages behind `make forward` (port 8889) now answer 401.
- Residual: the gRPC ports (master 19333, volume 18080, filer 18888, S3 gateway 18333) have no authentication, and the
  master's assign call there hands out write tokens. Only NetworkPolicy covers them: no pod may reach them. mTLS would
  need cert-manager.

### Dagster webserver
The open-source webserver has no login. It listens on 127.0.0.1:3001 only, and an nginx sidecar takes the Service port.
`DAGSTER_PROXY_PASSWORD` is generated into `.env` (also into an existing one). The proxy (`deploy/config/dagster/proxy.js`)
admits a request that has one of:

| Sent | By |
|---|---|
| basic auth with that password; the user name is not compared | `oauth2-proxy-dagster`, which sends the signed-in user's name |
| the header `Dagster-Cloud-Api-Token` | OpenMetadata ingestion (its connection's `token`), `dagster-exporter` |
| nothing, from 127.0.0.1 | `kubectl port-forward`: `make forward`, smoke, demos |

- `/server_info` (version numbers) stays open for the readiness probe.
- `make forward` to port 3010 needs no password. It takes cluster access, which already reads the Secret.
- The code-server gRPC port 4000 is still unauthenticated; only the webserver may reach it (NetworkPolicy).
- A change to the proxy's two files alone needs a pod restart: `up` restarts pods for changed images, env and Secrets.

### OpenSearch
The security plugin stays off: it needs transport TLS, a certificate per install and an initialised security index.
OpenSearch listens on 127.0.0.1 only (HTTP 9201, transport 9300), and an nginx sidecar takes the Service port 9200 and
asks for basic auth. `OPENSEARCH_PASSWORD` is generated into `.env` (also into an existing one). The proxy
(`deploy/config/opensearch/proxy.nginx.conf`) has one account, `openmetadata`, for OpenSearch's only client.

- No path is open. The kubelet cannot reach loopback, so the sidecar's exec readiness probe checks OpenSearch. The chart's
  TCP probes on 9200 remain and only reach nginx.
- The proxy's 32 MiB request and limit come out of OpenSearch's, so the `governance` quota is unchanged.
- The one account may do everything, as before: this is a login, not authorization.
- Before the change, the OpenMetadata pod read the cluster health and listed the indices without a login.

### Redpanda
The Kafka API (9092) asks for SASL/SCRAM-SHA-256 and the admin API (9644) for basic auth
(`deploy/config/redpanda/bootstrap.yaml`). Neither needs an enterprise licence. `REDPANDA_PASSWORD` is generated into
`.env` (also into an existing one) for the one account, `kafka`, a superuser: this is a login, not authorization. The
broker, `dagster-daemon` and `clickstream-producer` hold the password. The Spark server gets it from `dagster-daemon`, in
the stream's options.

- The account and both settings are applied when the cluster first starts. A topic volume written before keeps both ports
  open and gets no account, and its clients' logins fail: it has to be recreated (`docs/runbooks/k8s.md`).
- Open without a login on 9644: `/v1/status/ready` (probes and init containers), `/v1/cluster/health_overview` and the
  metrics.
- The HTTP proxy (8082), the schema registry (8081) and the RPC port (33145) have no login configured. Only NetworkPolicy
  covers them: no other pod may reach them.
- Before the change, the Dagster daemon pod created, wrote and deleted a topic and an admin API user without a login.

### Behind `make forward`
A forwarded request reaches the pod from 127.0.0.1, so what a service allows its own pod it also allows whoever runs the
forward. The SeaweedFS admin routes, `/vol/vacuum` among them, answer there without a login; from another pod they
answer 401 (checked 2026-12-25, #426). Prometheus (9090) has no login anywhere: only NetworkPolicy limits which pods
reach it. All forwards bind 127.0.0.1 and take cluster access.

## Consequences
- Traffic stays plaintext inside the cluster, as before.
- The Spark UI is protected by the network only. Spark and the code it runs still reach it on localhost.
- Code run in JupyterLab can read the Spark Connect token. JupyterLab is a listed client.
