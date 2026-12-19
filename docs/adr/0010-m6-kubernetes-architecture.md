# ADR-0010: M6 Kubernetes architecture (minikube, upstream-first Helm)

- Status: accepted
- Tag: **executive** for the plan, the VM size and the secrets approach (#226, 2026-12-18); **team** for the chart choices, the
  Superset operator and image delivery (tool swaps inside the approved plan, flagged in the next brief)
- Date: 2026-12-18
- Deciders: Staff Engineer; executive (plan, VM size, secrets)
- Inputs: `docs/milestones/M6.md`, `docs/research/0007-m6-k8s.md` (R6, cited as r6 s1..s4), ADR-0002, ADR-0008
- Amends: ADR-0002 (K8s section, see the amendment there)

## Context
M6 runs all six profiles on minikube from Helm charts. The plan fixed the policy (upstream charts first, one namespace per profile,
Compose config files as the single source, `make k8s-*` only). R6 measured the platform and rendered every candidate chart. This ADR
records the final choices so P7 and P8 build without re-deciding.

## Decision

### 1. Upstream-first policy
Each profile is an umbrella chart `deploy/k8s/<profile>/` (release `lh-<profile>`) with pinned upstream dependencies and a committed
`Chart.lock`. `charts/*.tgz` is gitignored and fetched by `make k8s-deps`. Own templates live in one library chart `deploy/k8s/lib/`
(Deployment, StatefulSet, Job, Service and Service-alias from a values entry). Every chart runs our pinned image, with the extras it
bundles (databases, Redis, workers, consoles, test pods) turned off. What values cannot express is patched by a Kustomize
post-renderer overlay in `deploy/k8s/<profile>/kustomize/`, never a fork. An overlay is added only with a row in the table in s3.
One-shot work is a Job, not a Helm hook. Chart versions are pinned; the repo URLs are pinned in `Chart.yaml`.

### 2. Final chart matrix
| Service | Choice | Pin and notes |
|---|---|---|
| trino | `trino/trino` 1.45.0 | `fullnameOverride: trino`, `server.workers: 0`, `/etc/trino` through `configMounts`, our digest |
| polaris | `polaris/polaris` 1.9.1 | set `image.tag` to our `tag@digest` explicitly (chart default is 1.9.0), relational-jdbc persistence; bootstrap and catalog-init are own Jobs |
| seaweedfs | `seaweedfs/seaweedfs` 4.58.0 | `allInOne.enabled`, other roles off, `global.seaweedfs.createClusterRole=false`; alias Services `seaweedfs`, `seaweedfs-s3` |
| dagster | **own templates** (P7, was `dagster/dagster` 1.13.33) | webserver, code server plus daemon, from our image and the Compose `dagster.yaml`/`workspace.yaml`; the upstream chart splits daemon and code server into more pods and needs its own Postgres secret and run launcher setup, none of which the one-container Compose design uses. Fallback of s3 |
| redpanda | **own StatefulSet** (P7, was `redpanda/redpanda` 26.3.2) | the Compose command line (dev-container, `--smp=1`, `--memory=512M`, Kafka listener 9092) on our digest; the chart renders TLS, sidecars and RBAC that a single dev broker does not need and its resources are set by a Go template that cannot be pinned to 768Mi plainly |
| keycloak | `codecentric/keycloakx` 7.4.1 | alias `keycloak` (chart Service is `<name>-http`); `KC_HOSTNAME=http://localhost:8180` and `KC_HOSTNAME_BACKCHANNEL_DYNAMIC=true` (r6 s3) |
| oauth2-proxy (x2) | `oauth2-proxy/oauth2-proxy` 10.7.4 | two releases, our env-var config, `SKIP_OIDC_DISCOVERY` as in Compose |
| opensearch | `opensearch-project/opensearch` 3.11.0 chart, **our 3.4.0 image** | `singleNode`, `DISABLE_SECURITY_PLUGIN=true`; chart's unpinned `busybox:latest` persistence init container is replaced by overlay (s3) |
| openmetadata | `open-metadata/openmetadata` **2.1.1** (matches our image, not the newer 2.1.2) | `image.repository: openmetadata/server`, dependencies chart off, two CronJobs off; the `run-db-migrations` initContainer replaces the Compose migrate service |
| superset | **Superset Kubernetes Operator 0.4.0** (`oci://ghcr.io/apache/superset-kubernetes-operator/charts/superset-operator`), one `Superset` CR | `watch.scope=namespaces`, `metrics.enabled=false`; the `apache/superset` chart 0.23.1 is deprecated. Risk accepted: API is `v1alpha1`, CRD is 2 MB and needs `kubectl apply --server-side` (`scripts/k8s.py` does it; chart and CRD are pinned together). Fallback: own template |
| prometheus | `prometheus-community/prometheus` 31.3.1 | server only (alertmanager, kube-state-metrics, node-exporter, pushgateway off); its ClusterRole is kept, it is needed to scrape the kubelet |
| grafana | `grafana-community/grafana` 15.5.0 | repo `https://grafana-community.github.io/helm-charts` (the old repo is deprecated); `rbac.create=false`, sidecars off |
| postgres-exporter | `prometheus-community/prometheus-postgres-exporter` 8.4.0 | `image.registry: docker.io` to match Compose |
| postgres (pgvector) | **own StatefulSet** in the library chart | `lakehouse/postgres` image, existing `init.sh`, PVC, `fsGroup`; CloudNativePG rejected (11 CRDs, cluster-scoped roles, operator RAM, musl image unverified) |
| cube | **own template** | no official chart; community charts are small and young. Fallback `gadsme/cube` |
| own templates | spark (standalone), jupyterlab, shop-api, clickstream-producer, audit-writer, chat, `rag-index` Job, dagster-exporter | library chart |
| cadvisor | dropped | Prometheus scrapes the kubelet |
| Bitnami | not used | its free catalog moved to `bitnamilegacy` in 2025 |

Cluster-scoped objects allowed: the Superset CRD, the Prometheus ClusterRole and binding, and the namespaces and quotas created by
`scripts/k8s.py`. Nothing else (a chart that adds one is configured or patched not to).

### 3. Kustomize overlays
Known now: opensearch (replace the `busybox:latest` init image with a pinned one). P7 and P8 append a row here for every overlay they
add: the chart, what is patched, and why values could not do it. A PR that adds an overlay without a row fails QA.

### 4. Namespaces, quotas, LimitRanges, aliases
- Namespaces `lakehouse-core`, `-etl`, `-governance`, `-bi`, `-ai`, `-obs`, created by `scripts/k8s.py` with the label `lakehouse/profile`.
- `ResourceQuota` per namespace: `limits.memory` = the profile budget in `[profiles]`, `requests.memory` = `[k8s.requests]`.
  `LimitRange` per namespace gives defaults (request 64Mi, limit 256Mi) so pods that leave resources unset are not rejected.
  `scripts/k8s.py` renders both from `deploy/budgets.toml`: one source.
- Every Service keeps its Compose name. Same-namespace alias Services (selector copy) cover charts that rename theirs (`seaweedfs`,
  `keycloak`, `dagster-webserver`, `superset`). `ExternalName` alias Services in a namespace cover names used from other profiles
  (`trino` in `lakehouse-bi` -> `trino.lakehouse-core.svc.cluster.local`). Trino's TLS SAN stays the short name. A unit test checks
  the alias map against the Compose `depends_on` and env references.
- Pod resources: `requests` = measured peak x 1.25 (at least 64Mi), `limits` = the Compose `mem_limit`.
- NetworkPolicies are out of scope (minikube's default CNI does not enforce them).

### 5. Config single source and secrets (executive, #226)
- `scripts/k8s.py` (stdlib) creates ConfigMaps from `deploy/compose/<svc>/` and the Superset `spec.config` string from
  `superset_config.py`. The Compose files are not copied into charts.
- **Secrets: native Kubernetes Secrets rendered from `.env` by `scripts/k8s.py`**, plus the Trino TLS PEM, only in the namespaces
  that use them. Never in Git, Helm values or release history; charts use `existingSecret` or `secretKeyRef`, and the Superset CR
  carries no credentials (`envFrom` a Secret). Etcd encryption at rest is enabled on the minikube cluster, RBAC denies `get secrets`
  to service accounts, each service gets its own ServiceAccount, and file mounts (mode 0400) are used where the image supports
  them. Cluster-admin can still read Secrets (accepted). Sealed Secrets rejected (no GitOps, per-cluster key). Vault or OpenBao
  injection (no Secret objects, about 300-400 MiB, needs `*_FILE` support in the images) is the recorded later target, not M6.
- Health checks become probes, volumes become PVCs on the standard class, dependencies are initContainers that wait on health
  endpoints. `make k8s-up` installs core, etl, governance, bi, ai, obs in order without `--wait`, then waits on every release.

### 6. Access and safety
- `kubectl port-forward` on 127.0.0.1 with the **same host ports as `deploy/ports.toml`** (Keycloak stays on 8180), so URLs, the
  Keycloak issuer and the verify scripts do not change.
- Agents run only `make k8s-*` (`k8s-doctor`, `k8s-deps`, `k8s-up`, `k8s-forward`, `k8s-smoke`, `k8s-down`, `k8s-reset CONFIRM=yes`,
  `demo-m6`). Each pins `--context minikube`; `scripts/k8s.py` refuses unless that context exists and its node is named `minikube`.
  Only those targets enter the `.claude/settings.json` allowlist; no raw `kubectl` or `helm` rule, and no deny is touched.
- `k8s-doctor` refuses to run while lakehouse containers are up under Compose, and deletes nothing it did not create.
- Ollama stays host-native at `http://host.minikube.internal:11434` (works as is, r6 s3).

### 7. Node, VM and budget guard
- minikube docker driver, one node, `--cpus 8`. **Docker Desktop VM 22 GiB (executive, 2026-12-18)**, so `MemTotal` is about 21.4 GiB.
  R6 recommended 24; the executive chose 22 because at 25.4 GiB host swap nearly filled with `qwen2.5:7b` loaded. Floor is about 18 GiB.
- Node allocatable is the **whole VM**, not `--memory` (r6 s2), and a node over the cgroup limit is OOM-killed, not evicted. So
  `scripts/k8s.py` computes the guard itself: `sum(requests) + control_plane <= MemTotal - margin`, with the numbers in `[k8s]`.
  Today that is 14.75 + 1.0 against 21.4 - 2.0 (the requests sum to 14.75 since P7 raised core to 5.0).
- Limits may overcommit up to the 25.25 GiB sum of the profile budgets on K8s only; the Compose rule is unchanged.
- Disk: `k8s-doctor` requires >= 20 GB free in the Docker VM disk (the images exist up to three times, r6 s2).
- Compose and minikube never run together (stack-lock). At a 22 GiB VM the Compose combinations above 21 GiB of limits do not
  fit; running them again needs the VM raised to 26 GiB first (ADR-0002 unchanged for Compose).
- vfkit is the recorded fallback if all six profiles do not fit under load; it was not spiked. P7 may revise the VM size after
  measuring and amends the `[k8s]` section through an ADR-0002 amendment.

### 8. Image delivery
Default (P7 uses the Compose tags instead; content-hash tags arrive in P8, see the P7 amendments): **`minikube image build -t <name>:<content-hash>`** from the same Dockerfiles as Compose. The hash covers the Dockerfile,
its context inputs and the lock files, and `scripts/k8s.py` skips tags already in the node (`minikube image ls`). The Compose tags
and digests stay the source for the drift test, which compares the pinned base images and tags, not built layers.
`K8S_IMAGES=load` runs `minikube image load` of the Compose-built images instead (exact parity, about 6 min cold, extra disk).
The registry addon is rejected (needs a host Docker daemon change). Publishing to GHCR is a security and exposure `decision`, not M6.
The nightly kind job uses `kind load docker-image` on the same tags. Superset's migrate Job re-runs only when the image tag
changes, hence content-hash tags.

### 9. Observability changes
- The Compose container panels use per-container cAdvisor series the kubelet does not emit (r6 s3). On K8s the dashboards get a
  `$namespace` variable and per-pod series, plus a second Prometheus scrape job on `/metrics/resource` for per-container memory.
  The Compose dashboards stay as they are; P8 adds the K8s variants.
- metrics-server is enabled for `kubectl top`.

### 10. CI
PR job (static): `helm lint`, `helm template` for every profile combination, `kubeconform` v0.8.0 (`-strict`,
`-kubernetes-version 1.35.1`, CRDs skipped or given a schema), kustomize v5.8.3, and the drift test (images, memory limits and
ports against `docker-compose.yml`). Nightly: standalone kind v0.33.0 with node image
`kindest/node:v1.35.8@sha256:07b2536e30b803ed61d1677a79df6115f798ce64c80f9e22f6ed45afd09323c0` on `ubuntu-24.04-arm`, starting with
`core` (+ `etl` if disk allows; the 14 GB runner disk is the limit) and `make smoke-core`. Helm is 4.3.x locally. minikube v1.39.0 and
k8s v1.35.1. Local `make demo-m6` stays the authoritative gate.

## Alternatives considered
- **`apache/superset` chart:** deprecated, and its worker cannot be switched off. Own template kept as fallback.
- **CloudNativePG for pgvector:** adds 11 CRDs, cluster-scoped roles and an operator pod, and an unverified musl image.
- **Registry addon or GHCR for images:** see s8.
- **Sealed Secrets, Vault:** see s5.
- **VM 24 or 25.4 GiB:** works, but leaves the host short of RAM with the 7B model loaded (executive chose 22).

## Consequences
- P7 owns `scripts/k8s.py`, the library chart, `core` and `etl`, the kustomize install, the `make doctor` K8s thresholds for a 22 GiB
  VM (the current `doctor.py` PASS band 25-27 GiB is for Compose) and the allowlist entries. P8 owns the other four charts, the
  Grafana K8s dashboards and the nightly job.
- Unverified until built: the Superset init with `import_assets.py`, Dagster chart 1.13.33, init.sh on a PVC, the five heavy image builds,
  the full six profiles under load. Each is an acceptance item for P7, P8 or Q6.

## Review
After Q6 measures requests, limits, peaks and node size, amend the `[k8s]` numbers and this ADR if a peak exceeds 85% of its limit or
the guard is within 10% of the VM.

## P7 amendments (2026-12-18)

- **etl is own templates.** Dagster and Redpanda use the library chart (rows above); the drift test therefore compares them with Compose one to one.
  Spark, JupyterLab, shop API and the clickstream Job were already own templates. No Kustomize overlay exists yet.
- **Image tags.** The charts reference the Compose tags (`lakehouse/dagster:1.13.33`, ...) so the drift test can compare images; `scripts/k8s.py`
  builds them with the host Docker, loads them into the node and records the image ID in the git-ignored `.k8s/images.json`; a changed ID
  restarts the workloads. Content-hash tags (above) move to P8, when Superset needs a registry-style pull.
- **Cross-namespace names.** ExternalName Services for every long-running Compose service of another profile (plus `seaweedfs-s3`) are rendered by
  `scripts/k8s.py` from `docker compose config` and applied outside Helm; a unit test checks the map against `depends_on`.


### Found by the first minikube run (2026-12-18)

`make k8s-up PROFILES=etl` and `make k8s-smoke PROFILES=etl` pass on minikube (Docker VM 27 GiB, Compose stack stopped).

- **Trino config.** subPath mounts into the upstream chart's read-only `/etc/trino` fail on the node (runc "not a directory"). All six Trino
  files go into the chart's own ConfigMap through `coordinator.additionalConfigFiles` (`--set-file`); a same-named key overrides the generated
  one. The chart's `health-check` reads the port from `config.properties`, so `scripts/k8s.py` resolves `${ENV:TRINO_*_PORT}` into
  `.k8s/trino-config.properties`.
- **Quota.** `[k8s.requests] core` is 5.0 GiB (was 4.5): Trino 2928Mi plus polaris, postgres, seaweedfs and the 256Mi bootstrap Job did not fit.
  The upstream polaris and trino charts roll with a surge pod, which cannot fit under the namespace `limits.memory`; `scripts/k8s.py`
  patches both Deployments to `Recreate` before and after each upgrade.
- **Polaris.** Its storage credentials also go in `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (the SDK default chain, as in Compose); without
  them every Iceberg commit returns 500. Readiness is on the `polaris-mgmt` Service (8182), not `polaris`.
- **Compose `command` is K8s `args`** (redpanda), and `SPARK_REMOTE` from the shared env ConfigMap is unset for the Spark server.
- **Operating notes.** Do not kill `helm` mid-run (the release stays `pending-install`; `make k8s-down` clears it). After `make k8s-down`,
  wait for the seaweedfs PVC to disappear before `make k8s-up`.

### Inconsistencies resolved (2026-12-18)

- **Aliases.** Namespaces, ResourceQuota and LimitRange render from `budgets.toml`; the ExternalName alias Services render from
  `docker compose config` because `budgets.toml` has no service map (issue #232 words all four as "from budgets.toml").
- **Image tags.** Content-hash tags (section 8) are P8 work; P7 ships the Compose tags with the image-ID state file.
- **VM size.** The 22 GiB VM stays the target the guard and the docs assume. The P7 smoke run used this machine's 27 GiB VM, so it was not
  measured at 22 GiB: Q6 repeats the full run at 22 GiB before M6 closes.

## P8 amendments (2026-12-18)

- **Superset and Cube use own templates** (library chart `workloads:`), not the Superset operator and the Cube chart: the operator pod does not
  fit the `bi` quota (section 2 is amended accordingly). Superset's init chain and the rag-index load are Helm hook Jobs (weight 0), so the
  server and chat start after them, as Compose `service_completed_successfully` does.
- **No OpenSearch overlay.** `persistence.enableInitChown: false` removes the unpinned busybox init container, which was the overlay's only job.
- **OpenMetadata** runs without Airflow: the `cron-deploy-pipelines` and `cron-reindex` CronJobs and the test pod are disabled, and the
  `airflow-secrets` reference is removed. Heap and `SERVER_HOST_API_URL` match Compose.
- **Database bootstrap** is a pre-install hook Job per profile that runs the SQL heredocs of `scripts/governance_db.sh`, `bi_obs_db.sh` and
  `ai_db.sh` (extracted by `scripts/k8s.py` into the ConfigMap `db-bootstrap`; one source with Compose).
- **Code and assets reach pods as ConfigMaps** (audit-writer, dagster-exporter, Cube model, Superset assets, ai code, rag corpus). A path is
  written with `--` for `/`; an init container copies the tree back. Apply is server-side (the rag corpus is over 256 KiB).
- **Observability.** cAdvisor is scraped from the kubelet on the node IP, port 10250 (job `kubelet-cadvisor`, RBAC `nodes/metrics`) instead of a `/metrics/resource` job. The
  containers dashboard is a K8s variant with a `$namespace` variable and per-pod series. Prometheus has no environment expansion, so
  `scripts/k8s.py` fills `deploy/k8s/obs/prometheus.yml.tmpl`.
- **Ollama.** `OLLAMA_URL` is overridden to `host.minikube.internal` (Compose uses `host.docker.internal`); Ollama runs on the host.
- **Nightly job** runs `make k8s-up PROFILES=core` and the smoke on minikube, not kind: `scripts/k8s.py` refuses every other context and node
  name (section 6), and the job then exercises the same path as a developer. A kind variant would need a second guard.
- **Deferred.** Content-hash image tags (section 8) stay with the Compose tags and the image-ID state file.
- **Operating note.** A Postgres PVC left by an earlier install keeps the earlier `.env` passwords; after `make reset` or a new `.env`, also run
  `make k8s-reset CONFIRM=yes` (or the roles fail with "password authentication failed").
- **Hook Jobs and the quota.** On an upgrade the running Deployment already holds its request, so a hook Job must fit in the rest of the
  quota: `rag-index` requests 64Mi (its limit stays 768Mi); with 256Mi the Job was rejected ("exceeded quota: budget").
- **Trino login in the smoke.** With governance the K8s smoke uses the svc-e2e and svc-notebooks service accounts over HTTPS, as the Compose
  smoke does.
