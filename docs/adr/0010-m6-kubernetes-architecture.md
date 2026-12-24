# ADR-0010: M6 Kubernetes architecture (minikube, upstream-first Helm)

- Status: accepted
- Tag: **executive** for the plan, the VM size and the secrets approach (#226, 2026-12-18); **team** for the chart choices, the
  Superset and Cube templates and image delivery (tool swaps inside the approved plan, flagged in the next brief)
- Date: 2026-12-18
- Deciders: Staff Engineer; executive (plan, VM size, secrets)
- Inputs: `docs/milestones/M6.md`, `docs/research/0007-m6-k8s.md` (R6, cited as r6 s1..s4), ADR-0002, ADR-0008
- Amends: ADR-0002 (K8s section, see the amendment there)
- Compose parts superseded by ADR-0011 (2026-12-20)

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
| opensearch | `opensearch-project/opensearch` 3.11.0 chart, **our 3.4.0 image** | `singleNode`, `DISABLE_SECURITY_PLUGIN=true`, `persistence.enableInitChown: false` (drops the chart's unpinned `busybox:latest` init container) |
| openmetadata | `open-metadata/openmetadata` **2.1.1** (matches our image, not the newer 2.1.2) | `image.repository: openmetadata/server`, dependencies chart off, two CronJobs off; the `run-db-migrations` initContainer replaces the Compose migrate service |
| superset | **own template** (library chart), `superset-init` as a hook Job | the Superset operator's pod does not fit the `bi` quota; the `apache/superset` chart 0.23.1 is deprecated |
| prometheus | `prometheus-community/prometheus` 31.3.1 | server only (alertmanager, kube-state-metrics, node-exporter, pushgateway off); its ClusterRole is replaced by our own without ConfigMaps (#334 amendment) |
| grafana | `grafana-community/grafana` 15.5.0 | repo `https://grafana-community.github.io/helm-charts` (the old repo is deprecated); `rbac.create=false`, sidecars off |
| postgres-exporter | `prometheus-community/prometheus-postgres-exporter` 8.4.0 | `image.registry: docker.io` to match Compose |
| postgres (pgvector) | **own StatefulSet** in the library chart | `lakehouse/postgres` image, existing `init.sh`, PVC, `fsGroup`; CloudNativePG rejected (11 CRDs, cluster-scoped roles, operator RAM, musl image unverified) |
| cube | **own template** | no official chart; community charts are small and young. Fallback `gadsme/cube` |
| own templates | spark (standalone), jupyterlab, shop-api, clickstream-producer, audit-writer, chat, `rag-index` Job, dagster-exporter | library chart |
| cadvisor | dropped | Prometheus scrapes the kubelet |
| Bitnami | not used | its free catalog moved to `bitnamilegacy` in 2025 |

Cluster-scoped objects allowed: the Prometheus ClusterRole and binding, and the namespaces and quotas created by
`scripts/k8s.py`. Nothing else (a chart that adds one is configured or patched not to).

### 3. Kustomize overlays
No overlay is in use. A PR that adds one appends a row here: the chart, what is patched, and why values could not
do it. A PR that adds an overlay without a row fails QA.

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
- NetworkPolicies deny ingress by default in every namespace and allow listed callers per workload (M8 amendment, #328).

### 5. Config single source and secrets (executive, #226)
- `scripts/k8s.py` (stdlib) creates ConfigMaps from `deploy/config/<svc>/` (`superset_config.py` is baked into the image from `deploy/images/superset/`). The Compose files are not copied into charts.
- **Secrets: native Kubernetes Secrets rendered from `.env` by `scripts/k8s.py`**, plus the Trino TLS PEM, only in the namespaces
  that use them. Never in Git, Helm values or release history; charts use `existingSecret` or `secretKeyRef`, and Superset reads
  its credentials through `envFrom`. Etcd encryption at rest is enabled on the minikube cluster, RBAC denies `get secrets`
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
- minikube docker driver, one node, `--cpus 8` (capped at Docker's CPU count, for the 4-CPU CI runner). **Docker Desktop VM 22 GiB (executive, 2026-12-18)**, so `MemTotal` is about 21.4 GiB.
  R6 recommended 24; the executive chose 22 because at 25.4 GiB host swap nearly filled with `qwen2.5:7b` loaded. Floor is about 18 GiB.
- Node allocatable is the **whole VM**, not `--memory` (r6 s2), and a node over the cgroup limit is OOM-killed, not evicted. So
  `scripts/k8s.py` computes the guard itself: `sum(requests) + control_plane <= MemTotal - margin`, with the numbers in `[k8s]`.
  Today that is 14.75 + 1.0 against 21.4 - 2.0 (the requests sum to 14.75 since P7 raised core to 5.0).
- Limits may overcommit up to the 25.25 GiB (25.5 GiB since the close-out amendment) sum of the profile budgets on K8s only; the Compose rule is unchanged.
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
The nightly job builds and loads the same tags through `scripts/k8s.py`. Superset's init hook Job re-runs on every upgrade;
content-hash tags are deferred.

### 9. Observability changes
- The Compose container panels use per-container cAdvisor series the kubelet does not emit (r6 s3). On K8s the dashboards get a
  `$namespace` variable and per-pod series; per-container memory comes from the kubelet's `/metrics/cadvisor` (job `kubelet-cadvisor`).
  The Compose dashboards stay as they are; P8 adds the K8s variants.

### 10. CI
PR job (static): `helm lint`, `helm template` for every profile combination, `kubeconform` v0.8.0 (`-strict`,
`-kubernetes-version 1.35.1`, CRDs skipped or given a schema), kustomize v5.8.3, and the drift test (images, memory limits and
ports against `docker-compose.yml`). Nightly: minikube on `ubuntu-24.04-arm` running `make k8s-up PROFILES=core` and
`make k8s-smoke` (not kind: `scripts/k8s.py` refuses every other context and node name, section 6). Helm is 4.3.x locally.
minikube v1.39.0 and k8s v1.35.1. Local `make demo-m6` stays the authoritative gate.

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
  builds them with the host Docker, loads them into the node and records the image ID in the cluster (Secret `lakehouse-rollout` in
  `lakehouse-core`, shared by all checkouts, #370); a changed ID restarts the workloads. Content-hash tags (above) move to P8, when Superset needs a registry-style pull.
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
- **Operating notes.** Do not kill `helm` mid-run (the release stays `pending-install`; `make k8s-down` clears it). `make k8s-down` keeps the data
  volumes, including SeaweedFS (`helm.sh/resource-policy: keep`), so the object store stays consistent with the Polaris catalog in
  Postgres; `make k8s-reset CONFIRM=yes` drops both.

### Inconsistencies resolved (2026-12-18)

- **Aliases.** Namespaces, ResourceQuota and LimitRange render from `budgets.toml`; the ExternalName alias Services render from
  `docker compose config` because `budgets.toml` has no service map (issue #232 words all four as "from budgets.toml").
- **Image tags.** Content-hash tags (section 8) are P8 work; P7 ships the Compose tags with the image-ID record in the cluster.
- **VM size.** The 22 GiB VM stays the target the guard and the docs assume. The P7 smoke run used this machine's 27 GiB VM, so it was not
  measured at 22 GiB: Q6 repeats the full run at 22 GiB before M6 closes.

## P8 amendments (2026-12-18)

- **Superset init and rag-index** are Helm hook Jobs (weight 0), so the server and chat start after them, as Compose
  `service_completed_successfully` does (sections 2 and 3 are updated for the own Superset and Cube templates and no overlay).
- **OpenMetadata** runs without Airflow: the `cron-deploy-pipelines` and `cron-reindex` CronJobs and the test pod are disabled, and the
  `airflow-secrets` reference is removed. Heap and `SERVER_HOST_API_URL` match Compose.
- **Database bootstrap** is a pre-install hook Job per profile that runs the SQL heredocs of `scripts/governance_db.sh`, `bi_obs_db.sh` and
  `ai_db.sh` (extracted by `scripts/k8s.py` into the ConfigMap `db-bootstrap`; one source with Compose).
- **Code and assets reach pods as ConfigMaps** (audit-writer, dagster-exporter, Cube model, Superset assets, ai code, rag corpus). A path is
  written with `--` for `/`; an init container copies the tree back. Apply is server-side (the rag corpus is over 256 KiB).
- **Observability.** cAdvisor is scraped from the kubelet on the node IP, port 10250 (job `kubelet-cadvisor`, RBAC `nodes/metrics`) instead of a `/metrics/resource` job. The
  containers dashboard is a K8s variant with a `$namespace` variable and per-pod series. Prometheus has no environment expansion, so
  `scripts/k8s.py` fills `deploy/k8s/obs/prometheus.yml.tmpl`.
- **Accepted risks.** The unverified kubelet certificate and the cluster-wide ConfigMap read, accepted here at first, are
  fixed: see the #334 amendment below.
- **Ollama.** `OLLAMA_URL` is overridden to `host.minikube.internal` (Compose uses `host.docker.internal`); Ollama runs on the host.
- **Deferred.** Content-hash image tags (section 8) stay with the Compose tags and the image-ID record in the cluster.
- **Volumes.** `make k8s-down` used to delete the SeaweedFS volume and keep Postgres, leaving Polaris pointing at missing files
  (audit-writer: "Failed to load table"). The volume is now kept; dropping Postgres instead was rejected as it destroys data.
- **Operating note.** A Postgres PVC left by an earlier install keeps the earlier `.env` passwords; after `make reset` or a new `.env`, also run
  `make k8s-reset CONFIRM=yes` (or the roles fail with "password authentication failed").
- **Hook Jobs and the quota.** On an upgrade the running Deployment already holds its request, so a hook Job must fit in the rest of the
  quota: `rag-index` requests 64Mi (its limit stays 768Mi); with 256Mi the Job was rejected ("exceeded quota: budget").
- **Trino login in the smoke.** With governance the K8s smoke uses the svc-e2e and svc-notebooks service accounts over HTTPS, as the Compose
  smoke does.

## Close-out amendment (2026-12-20, #257)

- **Trino limit.** The Review rule applied: the 2026-12-19 run (25.4 GiB VM) peaked at 2712 of 3072 MiB (88%), and the 22 GiB run
  at 2751 MiB (89.6%). The limit is now **3328 MiB** (82.7% of it at 2751), `[profiles] core` 6.25 GiB, and the quotas sum to 25.5 GiB
  (sections 4 and 7 say 25.25). Executive choice over keeping 3072, or lowering `-Xmx`, which risks query failures.
- **Trino request.** It stays at 2928Mi, above the measured peak. This is an exception to "peak x 1.25" (about 3390Mi), which would
  exceed the new limit. `[k8s]` numbers are unchanged.
- **Not re-measured.** The demo runs above used the 3072 MiB limit; the change only adds headroom.

## M7 amendment (2026-12-20, #262)

- **Etcd encryption at rest (section 5)** was missing at M6 close-out. Implemented in #281 (decision #263): `scripts/k8s.py`
  writes an `aescbc` key when it creates the cluster and starts the apiserver with it. The only host copy is
  `~/.minikube/files/var/lib/minikube/certs/lakehouse-encryption.yaml` (mode 0600), which minikube copies into the nodes of
  every profile on the machine. No key rotation. A cluster created earlier stays unencrypted: `up` warns, `smoke` fails.

## M8 amendment (2026-12-21, #313)

- **Limits.** The Review rule applied: the `demo-m7` run (2026-12-21, 22 GiB VM) peaked at 2770 of 3072 MiB for Spark (90.2%)
  and 2844 of 3328 MiB for Trino (85.5%). Spark is now **3456 MiB** (80.2% of it at 2770) and Trino **3520 MiB** (80.8% at
  2844). Peaks are 60 s samples, so the margin below 85% is deliberate.
- **Quotas, requests and VM unchanged.** Long-running limits are 6912 of the 7168 MiB `etl` quota and 5824 of the 6400 MiB
  `core` quota. A fresh install also runs both Polaris Jobs (512 and 64 MiB) at once, which fills `core` to exactly
  6400 MiB. Spark's request stays 2080Mi and Trino's 2928Mi: "peak x 1.25" would exceed both new limits (about 3463Mi
  and 3555Mi), so both are exceptions, as in the close-out amendment.
- **Heaps unchanged** (Spark driver 2g, Trino `-Xmx1700m`): the extra memory is headroom.
- **Not re-measured.** The peaks above were taken at the old limits.

## M8 amendment (2026-12-24, #409)

- **Trino limit.** The `demo-m7` run at `6adc9a7` peaked at 3059 of 3520 MiB (86.9%). The limit is now **3776 MiB** (81.0%
  at 3059) and `[profiles] core` **6.75 GiB** (6912 MiB), which a fresh install fills exactly with both Polaris Jobs
  running. The quotas of all six profiles sum to 26 GiB. Requests, VM and the heap (`-Xmx1700m`) are unchanged.
- **Not re-measured** at the new limit; the next clean-cluster `demo-m7` does that.

## M8 amendment: NetworkPolicies (#328)

- **Enforced.** Section 4 said minikube's default CNI does not enforce NetworkPolicies. On Kubernetes 1.37.0 with kindnet
  (`kindnetd:v20260820-69b56db7`) it does: a throwaway deny-all policy made a working connection time out. A new cluster
  is created with `--cni=kindnet`.
- **Rules.** Each installed profile's namespace gets a default-deny ingress policy, and each workload one policy that
  admits itself and the callers of `scripts/kube/network.py`, on those container ports only. `make up` applies them
  before the releases. A new connection between pods needs a row there.
- **Lifecycle.** `make up` refreshes the policies of every existing lab namespace, also of profiles not named, and after
  the releases deletes those no longer rendered, except in a namespace with a release the run did not upgrade (its pods
  may still need them); `make down` removes them. Only policies labelled
  `lakehouse/network-policy=true` are deleted.
- **JupyterLab.** Not admitted to `shop-api` or `redpanda`, although the shared settings name both: no notebook uses
  them.
- **Check.** `make smoke` fails unless a connection that no rule allows times out (from Trino, and with `etl` from
  JupyterLab into `core`).
- **Not restricted.** Egress; `kubectl port-forward` and `exec`; traffic from node processes running as root, the kubelet
  probes included.
- **Fails open.** The kindnet rules queue packets with `bypass`: while its agent is not running, nothing is filtered.

## M8 amendment: pod security (#329)

- **Contexts.** Non-root, no capabilities, no privilege escalation and `RuntimeDefault` seccomp everywhere; read-only
  root for our simple containers. No exceptions: a volume written by an earlier install is recreated, not taken over by a root
  container. The check is in `docs/runbooks/k8s.md` ("Pod security").
- **Namespaces** enforce Pod Security `baseline` and warn about and audit `restricted`.
- **Tokens.** `make up` turns the automount off on each namespace's `default` ServiceAccount.
- **Test hooks.** `make deps` strips `templates/tests/` from the fetched chart archives.

## M8 amendment: no Trino without a login (#341)

- **Profiles.** `etl` always installs `governance` (ADR-0002 amendment of 2026-12-22). `make up`, `smoke`, `forward` and
  the demos share that rule through `normalize_profiles`; `--keep-governance` is gone.
- **Trino.** One configuration (`deploy/config/trino/config.properties`): OAuth2 and file access control. The allow-all
  one and `TRINO_AUTH` are removed, and every client logs in to Keycloak.
- **Sets without `etl`** (`core` alone, or with `bi`, `ai`, `obs`) still install; without `governance` Trino refuses
  every query. The `core` smoke checks the refusal; the nightly run smokes `etl` to query Trino.

## M8 amendment: governance in every profile set (#345)

- **Profiles.** `normalize_profiles` adds `core` and `governance` to every set, so `make up`, `smoke`, `forward`, the
  demos and CI cannot run without Keycloak. This supersedes the `etl` condition and the "sets without `etl`" bullet of
  the #341 amendment above.
- **Removed.** The `core` smoke's refusal-only path, the skipped Cube checks of `bi`, the `BI_SSO` switch and the
  conditional Prometheus Trino job and Grafana login.

## M8 amendment: Prometheus RBAC and kubelet TLS (#334)

- **RBAC.** `prometheus.rbac.create` is false: the chart's rules are fixed. `deploy/k8s/obs/templates/prometheus-rbac.yaml`
  declares the same ClusterRole and binding without `configmaps`.
- **Kubelet TLS.** The kubelet serves a self-signed certificate (DNS name of the node, no IP SAN). `make up` reads that
  public certificate with `minikube ssh`, puts it in `lh-obs-prometheus-config`, and Prometheus trusts only it, with
  `server_name: minikube`. No kubelet setting changes, so an existing cluster needs no restart.
- **Renewal.** If the kubelet gets a new certificate, the `kubelet-cadvisor` target goes down until `make up` runs again.
  A checksum annotation replaces the Prometheus pod when its config or this certificate changes.
- **Rejected.** `serverTLSBootstrap` gives a cluster-CA certificate with an IP SAN, but every serving CSR needs approval
  (also at each renewal), and the kubelet serves no logs or exec until then. The API server proxy needs `nodes/proxy`.
- **Limit.** One node: a second kubelet needs its own certificate and name.
