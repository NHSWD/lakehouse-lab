# 0009: Security sweep of the Kubernetes deployment

Issue #316 (M8 T4). Audit date 2026-12-21, commit `0f51a5a`.

## Question
Where does the Kubernetes deployment fall short on non-root and `readOnlyRootFilesystem`, image digest pinning,
NetworkPolicies, secrets in env or logs, and RBAC scope?

## Scope and method
- **Rendered (verified):** the six charts with `helm template --kube-version 1.37.0` (helm 4.3.2), in a throwaway copy of the
  repo. The Trino `--set-file` catalog and config files were not all passed; they do not change any security context.
- **Live, read-only (verified):** minikube 1.39.0, Kubernetes 1.37.0. The releases were uninstalled at the time, so only
  namespaces, Secrets, ConfigMaps, RBAC, events and the finished Job pods existed. No long-running workload was inspected.
- **Images (verified):** default user from `docker image inspect` on the host. `busybox` was not present.
- Severity is for a single-node demo whose ports bind `127.0.0.1`. The main threat is code running in one pod (a notebook,
  a compromised dependency) reaching everything else.

## Findings
| ID | Severity | Finding | Proposed route |
|---|---|---|---|
| F1 | High | Every namespace gets every secret, and most workloads load all of them | Fix, issue A (platform-engineer) |
| F2 | Medium | Trino clients receive the server's TLS private key | Fix, issue A (platform-engineer) |
| F3 | High | No NetworkPolicy; any pod reaches any service | Fix, issue B (platform-engineer) |
| F4 | Medium | Several services have no authentication inside the cluster | Accepted risk, decision D |
| F5 | Medium | Containers run as root, and non-root is rarely enforced | Fix, issue C (platform-engineer) |
| F6 | Medium | Most containers keep default capabilities, privilege escalation and no seccomp | Fix, issue C |
| F7a | Low | Writable root filesystem in our own simple containers | Fix, issue C |
| F7b | Low | Writable root filesystem in stateful and third-party servers | Accepted risk, decision D |
| F8 | Low | Chart test pods use an unpinned `busybox` | Fix, issue C |
| F9 | Low | Locally built images are referenced by mutable tag | Accepted risk, decision D |
| F10 | Low | Superset image installs packages without hashes | Fix, issue E (platform-engineer) |
| F11 | Low | Prometheus reads ConfigMaps cluster-wide and skips kubelet TLS verification | Accepted risk, decision D |
| F12 | Low | ServiceAccount tokens are mounted where nothing uses them | Fix, issue C |
| F13 | Low | No Pod Security Admission labels on the namespaces | Fix, issue C |
| F14 | Low | Some secrets are passed as process arguments | Accepted risk, decision D |
| - | - | OpenMetadata default Fernet key | Already tracked, #325 |

### F1. Secrets are not scoped (verified)
- `lakehouse-secrets` has the same 50 keys in all six namespaces (`split_env` in `scripts/kube/render.py`, applied per
  profile in `objects.py`). They include the Postgres superuser password, the Keycloak admin and persona passwords, every
  client secret, the S3 keys and `LANGSMITH_API_KEY`, an external credential.
- `envFrom` loads all of it into Trino, Postgres, Spark, JupyterLab, Dagster, chat, Cube, Superset, Keycloak,
  audit-writer, dagster-exporter and the database and init Jobs.
- JupyterLab runs user code, and Spark Connect has no authentication (F4), so either one yields the whole set.
- ADR-0010 s5 says Secrets exist "only in the namespaces that use them". The code does not do that.
- Fix: one key list per workload (`secretKeyRef`, or one Secret per service), derived in `scripts/k8s.py`, with a unit
  test. Accept: JupyterLab has no `POSTGRES_PASSWORD`, `KEYCLOAK_ADMIN_PASSWORD` or other service's client secret.

### F2. Trino private key is distributed (verified)
- `deploy/config/trino/tls/trino.pem` holds certificate and key. `objects.py` copies the whole file into the `trino-tls`
  Secret of every namespace; the live Secrets checked (core, etl, bi, obs) each contain `PRIVATE KEY`.
- Cube, Dagster, JupyterLab, Prometheus, the exporter and audit-writer mount it only to verify the server (`TRINO_CA`).
  A holder can impersonate Trino to any client that trusts this certificate.
- The host file is mode 0644, documented in `scripts/gen_env.py` as demo only.
- Fix: also write a certificate-only file, give that to clients, keep the key in `lakehouse-core`. The key must be
  regenerated for existing setups.

### F3. No NetworkPolicy
- Verified: no `NetworkPolicy` is rendered or present.
- ADR-0010 s4 rules them out because "minikube's default CNI does not enforce them". The
  [minikube handbook](https://minikube.sigs.k8s.io/docs/handbook/network_policy/) (read 2026-12-21) still says so.
- **Inference:** this may be out of date. The cluster runs `kindnetd:v20260820-69b56db7`, its ClusterRole may list and
  watch `networkpolicies` (added by [minikube PR 19360](https://github.com/kubernetes/minikube/pull/19360), 2024-08), and
  its log shows an nftables policy sync loop. kind's kindnet enforces policies. Enforcement was **not** tested: that needs
  a write to the cluster.
- Fix, in order: (1) apply a throwaway deny-all policy and prove that a connection fails; (2) if it does, default-deny
  ingress per namespace plus an allow list, with a smoke check that a forbidden connection fails, and amend ADR-0010;
  (3) if it does not, stop and raise a decision (Calico costs RAM; the alternative is to accept the risk).

### F4. Unauthenticated services (inferred from configuration, not probed)
| Service | Why |
|---|---|
| Spark Connect 15002 and UI 4040 | no authentication configured; executes submitted code |
| SeaweedFS master 9333, volume 8080, filer 8888 | `enableSecurity: false`; only the S3 port checks keys, so the filer bypasses them |
| OpenSearch 9200 | `DISABLE_SECURITY_PLUGIN=true` |
| Redpanda 9092 and admin 9644 | dev-container mode |
| Dagster webserver 3000 | login is at oauth2-proxy, which an in-cluster caller skips |
| Trino (without `governance`) | `config.none.properties` |

Recommendation: accept for a single-user demo, and let issue B limit who can connect. If F3 cannot be enforced, the
decision must say that any pod has full access to the data.

### F5, F6, F7. Pod hardening (verified from rendered charts and image metadata)
- **Run as root** (image has no `USER` and the chart sets none): SeaweedFS, Cube, Postgres (the entrypoint drops to
  `postgres`), audit-writer, the database Jobs and `wait-postgres` init containers.
- **Non-root by image only:** Polaris admin tool, curl init containers, Dagster, shop-api, chat, rag-index, JupyterLab,
  Spark, Superset, dagster-exporter, OpenMetadata. Nothing enforces it. `runAsNonRoot` needs a numeric `runAsUser` where the
  image declares a user name.
- **Already set:** oauth2-proxy, Grafana, postgres-exporter and Prometheus have non-root, dropped capabilities and a
  read-only root. Polaris has non-root, dropped capabilities and seccomp. Trino, Keycloak and OpenSearch run as UID 1000
  with only part of the rest.
- The library chart already passes `securityContext` and `podSecurityContext`, so own templates need values only.
- F6 fix: `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault` everywhere;
  record any image that needs more.
- F7a (fix): read-only root, plus `emptyDir` where needed, for the curl and unflatten init containers, audit-writer,
  dagster-exporter and shop-api.
- F7b (accept): Postgres, Trino, Spark, JupyterLab, Superset, Dagster, chat, Cube, Keycloak, OpenSearch, OpenMetadata,
  SeaweedFS, Redpanda, Polaris. Each needs its write paths found and tested, for little gain here.

### F8, F9, F10. Images and supply chain (verified)
- All third-party workload images are pinned by digest, as are the Dockerfile bases. Spark jars have checksums and
  pgvector a pinned commit.
- F8: `polaris-test-connection` and `openmetadata-test-connection` use `busybox` with no tag. They are `helm test` hooks,
  which no `make` target runs. Fix: disable them in values, or pin them.
- F9: `lakehouse/*` images use tags such as `lakehouse/ai:1`, built and loaded locally. ADR-0010 defers content-hash tags.
- F10: `deploy/images/superset/Dockerfile` pins three package versions without hashes; other images use hashed lock files.

### F11, F12, F13. RBAC (verified)
- The only chart RBAC is the Prometheus ClusterRole: get, list, watch on nodes, `nodes/metrics`, services, endpoints, pods,
  ingresses, ConfigMaps and EndpointSlices. It has no access to Secrets. ADR-0010 lists the ConfigMap read and the
  unverified kubelet certificate as accepted risks, but no `decision` issue records them.
- `default` ServiceAccounts cannot `get secrets` (checked in core and obs); no lakehouse RoleBinding exists live.
- F12: Polaris, SeaweedFS, Trino and Keycloak (and the test pods) do not turn off token automount.
- F13: no `pod-security.kubernetes.io/*` label. Fix: `warn` and `audit` at `restricted`, `enforce` at `baseline` once
  issue C passes.
- Cluster-admin can read every Secret: accepted in ADR-0010 s5; restate it in decision D.

### Secrets in env and logs
- Env: see F1. No secret is a literal `value` in a rendered manifest, apart from chart-rendered Secrets (#325).
- F14: `superset-init` passes admin passwords with `--password`, and `polaris/catalog-init.sh` passes keys to `curl` as
  arguments. They are visible only to someone already inside the container or on the node.
- Verified clean: exact-match search for 55 distinct secret values (8 characters or more) found none in lakehouse
  ConfigMaps, in events, or in the logs of the finished Job pods (and `kube-system`).
- Etcd encryption is configured on the running apiserver. `polaris/bootstrap.sh` masks the root secret in its output.

## Recommendation
Tracked as: A = #327, B = #328, C = #329, E = #330, decision D = #331. In this order:
1. **Issue A** (F1, F2): scope secrets per workload and stop shipping the Trino key. Owner platform-engineer. Largest
   gain, and it does not depend on the CNI.
2. **Issue B** (F3): prove enforcement, then NetworkPolicies. Owner platform-engineer.
3. **Issue C** (F5, F6, F7a, F8, F12, F13): pod hardening. Owner platform-engineer.
4. **Issue E** (F10): hashed requirements for the Superset image. Owner platform-engineer.
5. **Decision D** (executive): accept F4, F7b, F9, F11, F14 and cluster-admin Secret access for a single-user local demo;
   revisit before any shared or multi-node cluster.

A, B and C touch the same charts, so run them one after another. Add A's and C's checks to `make smoke` or unit tests.

## Docs that disagree with the code
- ADR-0010 s5: Secrets "only in the namespaces that use them" (F1).
- ADR-0010 s5: "each service gets its own ServiceAccount". Only SeaweedFS and Prometheus have one; the rest use `default`.
- ADR-0010 s5: "file mounts (mode 0400)". No Secret mount sets 0400.
- ADR-0010 s4: default CNI does not enforce NetworkPolicies (unconfirmed for this version, F3).

## Open unknowns
- Whether kindnet in this cluster enforces NetworkPolicy.
- Logs of long-running services (Dagster, JupyterLab, Trino, Keycloak, OpenMetadata, Superset and others): not checked,
  because they were not running. Re-run the value search after the next `make up`.
- Effective UID and writable paths of running containers: taken from manifests and image metadata, not from processes.
- F4 reachability was not probed.
- #325: the render shows `openmetadata-fernetkey-secret` with `FERNET_KEY` and no override in our values, which supports
  the claim. The value was not read or compared.
- No vulnerability scan of images or dependencies (out of scope).

## Sources
- Repo at `0f51a5a`: `deploy/k8s/`, `scripts/kube/`, `scripts/gen_env.py`, `deploy/images/`, `deploy/config/`,
  `docs/adr/0010-m6-kubernetes-architecture.md`.
- Charts: trino 1.45.0, polaris 1.9.1, seaweedfs 4.58.0, keycloakx 7.4.1, oauth2-proxy 10.7.4, openmetadata 2.1.1,
  opensearch 3.11.0, grafana 15.5.0, prometheus 31.3.1, prometheus-postgres-exporter 8.4.0.
- <https://minikube.sigs.k8s.io/docs/handbook/network_policy/> (read 2026-12-21).
- <https://github.com/kubernetes/minikube/pull/19360> (merged 2024-08-21).
- <https://github.com/kubernetes/minikube/issues/19871> (closed as not planned, 2025-05-10).
