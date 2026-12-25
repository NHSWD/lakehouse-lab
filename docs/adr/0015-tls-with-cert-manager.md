# ADR-0015: TLS with cert-manager

- Status: accepted (2026-12-24, #401: 1a, 2a, 3a, 4a under "Choices")
- Date: 2026-12-23
- Issue: #399 (parent #398)
- Research: `docs/research/0012-cert-manager-tls.md`

## Context
Only Trino serves TLS. Its CA and certificate are git-ignored files of one checkout (#396, #397). The executive wants
cert-manager to issue certificates, and a service gets TLS **only if that makes it more secure or more convenient**
(2026-12-23). #398 puts public certificates and mutual TLS out of scope.

**Security.** Pods drop all capabilities, ingress is denied by default, traffic stays on one node and host ports are
loopback forwards. Reading plaintext that is left should take root on the node, which can read the keys too (reasoning,
not tested: research 0012 "Exposure today"). TLS on more services would therefore protect little here.

**Convenience.** `http://localhost` needs no setup, and browsers treat it as a secure context. HTTPS would first require
trusting the lab's CA, and every client of that service would need the CA. TLS is a convenience gain only where TLS is
already required: Trino (tokens are accepted over HTTPS only, ADR-0006).

## Decision
Install cert-manager and use it for **Trino only**. Everything else stays as it is.

### CA setup
| Object | Where | Setting |
|---|---|---|
| `Issuer` `selfsigned` | `lakehouse-cert-manager` | bootstraps the CA |
| `Certificate` `lakehouse-ca` | `lakehouse-cert-manager` | `isCA`, ECDSA P-256, 10 years, `rotationPolicy: Never`; name constraints: DNS `localhost`, `trino`, `trino.lakehouse-core.svc`, `trino.lakehouse-core.svc.cluster.local`, IP 127.0.0.1 |
| `ClusterIssuer` `lakehouse-ca` | cluster | signs from the CA Secret |
| `Certificate` `trino` | `lakehouse-core`, Secret `trino-cert` | 90 days, renew 30 days before, ECDSA P-256, PKCS8, usages digital signature and server auth, `CombinedPEM`; SANs `localhost`, `trino`, `trino.lakehouse-core.svc`, `trino.lakehouse-core.svc.cluster.local`, 127.0.0.1 |

A service added later needs its names added to the constraints, which means a new CA and trusting it again.

- **Install:** a chart of its own under `deploy/k8s/` with cert-manager v1.22.0 as a pinned dependency (`make deps`,
  `Chart.lock`, images by digest), installed before `core` and always selected. `crds.enabled` and `crds.keep` true,
  `startupapicheck` off (`make up` waits for the Certificates and retries while the webhook starts). Its namespace gets
  the same quota and NetworkPolicy treatment as the others; the API server must reach the webhook (kindnet does not
  block it under default deny, measured in #413). The namespace is `lakehouse-cert-manager`, like the profiles'; the CA
  objects are `deploy/k8s/cert-manager/ca.yaml`, applied after the release, so `make down` leaves them.
- **The CA survives `make up`:** its key exists only in the CA Secret. `make up` applies the same objects again and
  cert-manager keeps an existing, valid Secret. `make down` keeps namespaces and Secrets. Only `make reset` or
  `minikube delete` removes it; the next cluster gets a new CA. No checkout holds a key, so any checkout can run
  `make up`, and the refusal of #397 goes.
- **In-cluster trust:** `scripts/k8s.py` waits for the Trino Certificate, reads its `ca.crt` and writes it, public
  certificate only, to the `trino-ca` Secret (key `ca.pem`) in the client namespaces, as today. Clients do not change.
  No trust-manager.
- **Host trust:** `make up` and `make forward` write the same `ca.crt` to the git-ignored `deploy/config/tls/ca.pem`,
  overwriting it. Host scripts, smoke and evals read it. Browsers: see choice 3.
- **Renewal:** automatic. The HTTPS listener rereads the PEM; part 2 forces a renewal and checks internal communication
  too. The CA changes only on a new cluster.
- **Trino:** reads `tls-combined.pem` as keystore and `ca.crt` as internal truststore.

### Cost to security
cert-manager's controller can read and write Secrets in every namespace. It is a new component with that power and is
accepted only for what it gives here: issuance and renewal in the cluster. cainjector can read every Secret too, and
the webhook only `lh-cert-manager-webhook-ca`, the CA of its own certificate (it can also create Secrets in its
namespace). All three mount an API token. `make smoke` allows these accounts, the webhook for that one Secret, and no
other.

The upstream RBAC grants more than this lab uses, and more than reading Secrets (#415):

- The controller can create and delete Pods and Services in every namespace, and create, change and delete Ingresses
  and HTTPRoutes, for ACME HTTP-01 solvers, although there is no ACME issuer. Creating Pods includes running one under
  any ServiceAccount of its namespace, and a privileged one where Pod Security does not forbid it (`kube-system`).
- cainjector can patch webhook configurations, APIServices and CRDs in the whole cluster. Its arguments turn off what
  it does not need, not the right to do it.

The chart (v1.22.0) cannot drop single rules: `global.rbac.create` is all or nothing, and turning controllers off
leaves their rights. Removing them means keeping our own copy of its RBAC and checking it at every upgrade, so they
are accepted.

## Inventory
"No" reasons: **L** = protects nothing beyond the Context above and costs a CA in every client; **B** = a browser UI,
`http://localhost` is more convenient; **N** = no native TLS, would need a proxy; **I** = never leaves the pod or is
closed to all pods. Setup Jobs and clients serve nothing.

| Profile | Service (ports) | TLS | Reason, and how |
|---|---|---|---|
| core | Trino HTTPS 8443 | **yes** | already required; certificate from cert-manager, no per-checkout files |
| core | Trino HTTP 8080 | no | health checks and waiters only, queries refused; see exception 1 |
| core | SeaweedFS S3 8333 | no | L; SigV4 never sends the secret key; five clients and the stored catalog endpoint would change |
| core | SeaweedFS master 9333, volume 8080, filer 8888 | no | L; JWT and white list stay (ADR-0013) |
| core | SeaweedFS gRPC ports, metrics 9327 | no | gRPC TLS is mutual, out of scope; no pod may reach gRPC |
| core | PostgreSQL 5432 | no | L; SCRAM never sends the password |
| core | Polaris API 8181, management 8182 | no | L; client secrets and vended S3 credentials cross it in clear, see choice 1 |
| etl | Spark Connect 15002 | no | N; the Python token workaround of ADR-0013 stays |
| etl | Spark UI 4040, driver ports | no | I; B |
| etl | Dagster webserver 3000 (nginx proxy) | no | L; reached by oauth2-proxy and two in-cluster readers |
| etl | Dagster code server 4000 | no | N |
| etl | Redpanda Kafka 9092, admin 9644 | no | L; SASL/SCRAM stays; renewal would need restarts |
| etl | Redpanda RPC 33145, proxy 8082, schema registry 8081 | no | I |
| etl | shop API 8000 | no | L; mock data |
| etl | JupyterLab 8888 | no | B; only oauth2-proxy reaches it |
| etl | clickstream-producer | - | client only |
| governance | Keycloak 8080 | no | L, B; see choice 1. HTTPS would change the issuer URL of every SSO client |
| governance | Keycloak management 9000 | no | I |
| governance | oauth2-proxy (Dagster, Jupyter) 4180 | no | B |
| governance | OpenMetadata 8585, admin 8586 | no | B; L |
| governance | OpenSearch 9200 (nginx proxy) | no | L; one client, basic auth |
| governance | audit writer 8700 | no | L; one caller, Trino |
| governance | governance-db, openmetadata-ingestion | - | clients only |
| bi | Cube REST 4000, SQL 15432 | no | N; L |
| bi | Superset 8088 | no | B |
| bi | superset-init, bi-db | - | clients only |
| ai | chat 8501 | no | B |
| ai | Ollama 11434 (host process) | no | N; not a cluster service, traffic stays on the Mac |
| ai | rag-index, ai-db | - | clients only |
| obs | Grafana 3000 | no | B |
| obs | Prometheus 9090 | no | B; L |
| obs | postgres-exporter 9187, Dagster exporter 9400 | no | L; metrics |
| obs | obs-db | - | client only |
| all | Kubernetes API, kubelet 10250 (cAdvisor), metrics-server, cert-manager webhook | as today | the cluster's own TLS |

## RAM cost
Measured in #413 (cgroup `memory.peak` on the node; the chart sets no requests or limits).

| Pod | Peak | Request | Limit |
|---|---|---|---|
| controller | 35 Mi | 64 Mi | 128 Mi |
| webhook | 18 Mi | 64 Mi | 64 Mi |
| cainjector | 16 Mi | 64 Mi | 128 Mi |

Requests are the floor of `request_min_mib`. `deploy/budgets.toml`: requests +0.25 GiB and quota +0.5 GiB, in every
combination. All profiles go from 14.75 to 15.0 GiB of requests; with 1.0 for the control plane that is 16.0 against the
guard's 19.4 (21.4 - 2.0).

## Plaintext exceptions (on the selected service)
1. **Trino HTTP 8080 stays open** (choice 4a). Kubelet probes and the `wait-trino` init containers use it for
   `/v1/info`; Trino refuses authentication over it. It is also forwarded to host port 8090, which `make smoke` reads.
   Closing it would change four charts (core, etl, governance, bi) and protect nothing.

## Choices (decided in #401)
The executive chose the recommended option of 1 to 3, and 4a: keep exception 1.

1. **Which services get TLS?**
   - (a) Trino only.
   - (b) Also Keycloak and Polaris, which carry client secrets (Keycloak also user passwords). Changes every SSO client,
     the issuer URL, the redirect URIs and every catalog client.
   - (c) Every service that can.
   - **Recommended: a.** b and c add much work and failure surface for no attacker they would stop here.
2. **Is cert-manager worth it for one certificate?**
   - (a) Install it.
   - (b) Let `scripts/k8s.py` generate the CA and certificate into a cluster Secret when missing. No extra RAM or
     cluster-wide Secret access, and the checkout problem is solved, but we own renewal and #398 changes.
   - **Recommended: a**, as asked for: renewal comes with it and a later service is one `Certificate`. b is the cheaper
     answer if only the checkout problem matters.
3. **How does a browser on the Mac trust the CA?** It matters for Trino's web UI only.
   - (a) A target `make trust-ca` that the user runs, adding the CA to the login keychain, with the removal command
     documented. Name constraints limit what a leaked CA key could sign.
   - (b) Nothing: accept the browser warning, as today.
   - (c) `make up` changes the keychain itself.
   - **Recommended: a.** A project should not change the system's trust store unasked.

## Parts
In this order. Part 1 is #413.

### 1. `feat(k8s): install cert-manager and the lab CA`
- [ ] `make up` installs cert-manager v1.22.0 from a locked chart with images by digest; `make down` removes the release
- [ ] The CA exists with the settings above; a second `make up` and a `down`/`up` leave its fingerprint unchanged
- [ ] The namespace has a quota and NetworkPolicies; the pod security test covers its pods
- [ ] `deploy/budgets.toml` holds requests and quota from measured memory; `make up` with all profiles passes the guard
- [ ] Unit tests and `make smoke` check that the ClusterIssuer is Ready

Hot files: `deploy/k8s/` (new chart), `deploy/budgets.toml`, `scripts/kube/`, `scripts/budget.py`.

### 2. `feat(k8s): issue Trino's certificate with cert-manager` (after 1)
One part: server and clients must change CA together.
- [ ] Trino serves the cert-manager certificate; in-cluster clients and host scripts verify it with the CA
- [ ] `make up` from a checkout with no TLS files works against an installed cluster and keeps the CA
- [ ] An installed cluster upgrades: clients are restarted on the new CA and the old `trino-tls` Secret is removed
- [ ] A forced renewal is served without a restart, or the restart it needs is automated; internal queries still work
- [ ] Python 3.14 clients accept the chain (strict X.509 checking)
- [ ] `ensure_tls`, `--tls-dir`, `check_trino_tls` and `deploy/config/trino/tls` handling are gone
- [ ] Runbooks (`k8s.md`, `m3.md`, `m4.md`), the `live-verify` skill, unit tests and `make smoke` are updated

Hot files: `scripts/gen_env.py`, `scripts/kube/`, `deploy/k8s/core/`, `deploy/config/trino/`, `governance/check_*.py`,
`ai/evals/`, `.claude/skills/live-verify/`.

### 3. `feat: trust the lab CA on the host on request` (after 2; only with choice 3a)
- [ ] `make trust-ca` adds `deploy/config/tls/ca.pem` to the login keychain; the runbook says how to remove it
- [ ] A browser opens Trino's UI on 8443 without a warning (checked by hand, recorded in the PR)

Hot files: `Makefile`, `docs/runbooks/k8s.md`.

## Consequences
- One CA per cluster, no TLS files to copy between checkouts, and certificates that renew themselves.
- A new cluster means a new CA: trust it again.
- Plain HTTP stays between services. Revisit this if the lab leaves one node, publishes a port beyond loopback or runs
  untrusted pods.
- The gRPC residual of ADR-0013 (SeaweedFS) stays: it needs mutual TLS.

## Alternatives considered
- **TLS everywhere:** rejected by the executive's rule; Spark Connect, Dagster and Cube would also need a proxy each.
- **trust-manager:** another component and its RAM to copy one public certificate that `make up` already copies.
- **A service mesh:** mutual TLS is out of scope, and its RAM does not fit the value.
