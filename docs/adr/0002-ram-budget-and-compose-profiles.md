# ADR-0002: RAM budget and Compose profile strategy

- Status: accepted, amended 2026-12-14 (M2: `etl` 7 to 8 GiB), 2026-12-15 (M3: limits trimmed, `core` 5.5, `etl` 7), 2026-12-16 (M4: cap 24 GiB, VM 26 GiB, **executive**) and 2026-12-18 (M6: K8s budget model, VM 22 GiB, **executive**), 2026-12-20 (M6 close-out: `core` 6.25; M7: Compose rule retired, **executive**)
- Tag: **team** (ratifies the master-plan guard-rail; no scope change)
- Date: 2026-12-11
- Deciders: Staff Engineer
- Inputs: `docs/MASTER_PLAN.md` (RAM guard-rail), `docs/research/0001-make-doctor.md` (sections 3 and 4)

## Context
The lab runs on a 32 GB M1 Max (arm64) inside Docker Desktop, next to macOS, an IDE and Claude Code. The master plan sets a
guard-rail (VM about 24 GB, a running profile at or under about 20 GB) and names six profiles, but nothing yet says what each
profile contains, how much it may use, how that is enforced, or which host ports it owns. `make doctor` ships with provisional
numbers that this ADR must own.

All per-service figures below are **estimates from upstream sizing guidance, not measurements**. They are budgets (limits), and
the first measured values replace them (see Review).

## Decision

### 1. Budget
| Pool | GiB | Notes |
|---|---|---|
| Host | 32 | |
| Host reserve (macOS, IDE, Claude Code, native Ollama) | 8 | never given to Docker |
| Docker Desktop VM | 24 | target allocation |
| VM overhead (kernel, page cache, Docker daemon) | 4 | not allocatable to services |
| **Service budget** | **20** | sum of `mem_limit` of every running service |

Rule: **the sum of `mem_limit` over the running services must be <= 20 GiB** (24 GiB from the 2026-12-16 amendment). Limits, not observed usage, are what is summed, so
the check is static and reproducible.

### 2. Profiles
Profiles are additive. `core` is always selected; there are no profile-less services, so `docker compose up` with nothing selected
starts nothing. Budgets are `mem_limit` sums in GiB (estimates).

| Profile | Contents | Budget |
|---|---|---|
| `core` | SeaweedFS (master, volume, filer, S3), Polaris, Postgres (shared: Polaris, Dagster, Keycloak, OpenMetadata, later pgvector), Trino | 5.5 |
| `etl` | Spark, Dagster (webserver + daemon), dbt runner, JupyterLab, Redpanda (ADR-0005) | 7 |
| `governance` | Keycloak, OpenMetadata + OpenSearch (**cap 4**, see below), SSO proxies, audit writer (ADR-0006) | 6 |
| `bi` | Superset, semantic layer | 3 |
| `ai` | chat UI, RAG service (pgvector lives in the core Postgres) | 2 |
| `obs` | Prometheus, Grafana | 1.5 |
| | Sum of all profiles | 25 (5 over budget, on purpose) |

The full stack is **not** meant to run at once. Allowed combinations are any set of profiles whose budgets sum to <= 20 that
includes `core`. Examples: `core+etl` = 12.5 (the M1 and M2 demos), `core+etl+governance` = 18.5 (M3), `core+etl+governance+bi+obs` = 23 (M4, amended 2026-12-16),
`core+etl+governance+bi+ai` = 23.5 (M5 full, ADR-0008; replaces the 16.5 M5 persona demo). Each milestone demo declares its profile set.

**Plan wording:** the master plan says M1 runs "Compose profile `core`" with Spark, Dagster and dbt. This ADR supersedes that
wording: those three live in `etl`, so the M1 demo runs `core+etl`. The M1 scope itself is unchanged.

Rules for membership: a service lives in exactly one profile; a profile may depend on `core` but never on another optional
profile (shared needs go into `core`); every service that publishes a host port appears in `deploy/ports.toml` under its profile (services without a host port, such as the RAG service, the dbt runner and the Dagster daemon, are exempt).

### 3. Specific constraints
- **Every container sets `mem_limit`**, and JVM services set `-Xmx` to at most 70% of it, so the budget is real and OOM kills hit the
  offender, not the VM.
- **Metadata platform cap: 4 GiB** including its search/index backend. This is the budget input for the OpenMetadata vs DataHub
  ADR; a candidate that cannot fit is rejected on RAM grounds. The cap counts the long-running services (OpenMetadata server
  and OpenSearch); one-shot jobs (migration, ingestion) exit and do not count against it, but the `make up` guard still sums them.
- **Ollama runs natively on the host**, not in Docker (Docker on macOS has no Metal GPU access). It is paid from the 8 GiB host
  reserve, so local models are limited to small ones (embedding model plus a model of about 3 GiB or less). Anything larger
  requires stopping other profiles first and is out of scope for the default demos.
- **Images are pinned and multi-arch with an arm64 variant**; an image that only runs under emulation is rejected (ADR-0001).
- A PR that adds or resizes a service states its `mem_limit` and the resulting profile total in the PR's "RAM impact" section.

### 4. Enforcement
| Where | What | Owner |
|---|---|---|
| `make doctor` | Docker VM `MemTotal` thresholds below; host RAM >= 31 GiB; ports of the selected profile are free | platform-engineer (exists) |
| `make up PROFILES=...` (follow-up) | sums `mem_limit` of the resolved services and refuses above 20 GiB | platform-engineer |
| Compose smoke test in CI (follow-up) | the same sum, on the rendered config of every documented profile combination | platform-engineer / qa-reviewer |
| `docker stats --no-stream` in each milestone demo | measured usage recorded against the budget | qa-reviewer |

**Doctor thresholds (final, ratifying the provisional values):** VM `MemTotal` PASS 22-26 GiB; WARN 12-22 (enough for `core`
plus one small profile only) and WARN above 26 (leaves the host under 6 GiB); FAIL below 12. Host RAM below 31 GiB is a WARN.

### 5. Host ports
Adopted from `docs/research/0001-make-doctor.md` section 4: bind `127.0.0.1` only, containers keep their internal ports, only the
host side moves, and 5000/7000 (AirPlay) and 80/443 are never used. `deploy/ports.toml` is the single source of truth and is
organised per profile.

| Profile | Host ports |
|---|---|
| `core` | SeaweedFS master 9333, volume 9340, filer 8889, S3 8333; Polaris 8181 (+8182 mgmt); Trino 8090; Postgres 5432 |
| `etl` | Dagster 3010; Spark UI 4040, master UI 8091, history 18080; JupyterLab 8888; Redpanda Kafka 19092, admin 9644, schema registry 8081, Console 8092 |
| `governance` | Keycloak 8180; OpenMetadata 8585; SSO proxies 8150 (Dagster) and 8151 (JupyterLab) |
| `bi` | Superset 8088; semantic layer port chosen in its ADR, from the free range 8100-8149 (8150-8159 are the SSO proxies, 8180-8182 belong to Keycloak and Polaris) |
| `ai` | chat UI 8501 (Streamlit) or 8000 (Chainlit); Ollama 11434 (host-native) |
| `obs` | Prometheus 9090, Grafana 3030 |

Ollama is host-native, so its port is expected to be in use whenever it runs; the `ports.toml` follow-up (#21) must let doctor
skip or relabel such host-owned ports rather than report them as conflicts.

Upstream default ports in the research note were taken from memory; each is re-verified when its service lands.

**Amendment (2026-12-14, M2; plan decision #114, ADR-0005):** `etl` goes from 7 to 8 GiB. M1 limits sum to 5.5 and M2 adds
Redpanda, JupyterLab, the shop API and the producer (about 1.7), which does not fit in 7. The tables above show the new figures.
`core+etl+governance` now equals the 20 GiB limit; M3 must fit inside it or shrink limits using measured `docker stats`.

**Amendment (2026-12-15, M3; ADR-0006 s8, plan decision 1 in #140):** limits are trimmed from the M2 `docker stats` peaks
(runbook m2) so `core+etl+governance` has real slack. Rule: a trimmed limit stays at or above about 1.5x the observed peak, and
a JVM limit never drops below its `-Xmx` / 0.7. Trino (2.1 of 2.5 GiB), Spark (2.6 of 3.0 GiB), the Dagster daemon and Polaris
(`-Xmx700m`) are not touched.

| Service | Peak MiB | Limit now | Limit after |
|---|---|---|---|
| dagster-webserver | 145 | 1024 | 512 |
| jupyterlab | 235 | 768 | 512 |
| seaweedfs | 463 | 1024 | 768 |

`core` goes from 5.56 to 5.31 GiB of limits, `etl` from 7.19 to 6.44. The profile budgets become `core` 5.5 and `etl` 7 (the
`etl` 8 of the M2 amendment is withdrawn), `governance` stays 6 and holds exactly the ADR-0006 s8 list. `core+etl+governance`
is 18.5 of budget and 17.75 of limits, 2.25 GiB under the 20 GiB cap, which does not move. The three limits change in `docker-compose.yml` in the same PR as this amendment. If a measured peak after the trim exceeds 85% of its new limit, the limit goes back and this table is amended.

**Amendment (2026-12-16, M4; tag: executive, plan decision 1 in #175; ADR-0007 s7):** the cap goes from **20 to 24 GiB** so that
`core+etl+governance+bi+obs` (5.5 + 7 + 6 + 3 + 1.5 = 23 GiB of budget) fits with 1 GiB of slack. The Docker Desktop VM must be at least
**26 GiB**, which leaves the host 6 GiB (the 28 GiB VM rejected below is still rejected). Docker reports `MemTotal` about 0.6 GiB under
the setting, so `make doctor` passes between 25 and 27 GiB reported, warns below 25 (the full M4 set may not fit) and above 27, and fails
below 12 as before. The `bi` (3) and `obs` (1.5) budgets are unchanged; `obs` has only 0.03 GiB of slack (limits 1.47). M3 peaks were 9.44 GiB
against 16.69 GiB of limits, so real use stays far below the cap. The tables above keep their figures, with the rule now "sum of `mem_limit` <= 24 GiB".
The M4 combination in section 2 is `core+etl+governance+bi+obs` = 23.

**Amendment (2026-12-18, M4 follow-up #198; tag: team, inside the 24 GiB cap; ADR-0007 s7):** the first clean-state `make demo-m4`
measured peaks above the 85% review line: Trino 2388 of 2560 MiB (93%; 2553 in an earlier sample), Cube 461 of 512, Grafana 640 of 640.
Limits: `trino` 2560 to **3072** (`-Xmx1700m` unchanged; 2617 MiB, 85.2%, at the new limit, kept), `cube` 512 to **768** (575 of 640 on the rerun), `grafana` 640 to **768**. Budgets: `core` 5.5 to **6**
(limits 5.81), `bi` 3 to **2.5** (2.5), `obs` 1.5 to **1.75** (1.59); `etl` 7 and `governance` 6 are unchanged. The M4 combination is
6 + 7 + 6 + 2.5 + 1.75 = **23.25 GiB** of budget and 21.25 GiB of limits against the 24 GiB cap; the cap does not move. Real use is
unchanged (peaks 11.5 GiB); only the headroom before an OOM kill grows.

**Amendment (2026-12-18, M6 Kubernetes; tag: executive, decision #226 and the VM size chosen in chat; ADR-0010 s4 and s7):** a new
K8s budget model applies **on minikube only**. The Compose rule (sum of `mem_limit` <= 24 GiB) is unchanged.
- **VM:** the Docker Desktop VM for K8s is **22 GiB** (`MemTotal` about 21.4 GiB). R6 measured the six profiles at a real peak of about
  12 GiB and requests of about 14.6 GiB including the control plane. 22 GiB leaves about 10 GiB to macOS and native Ollama with
  `qwen2.5:7b` loaded; at 25.4 GiB host swap nearly filled. Compose and minikube never run together. Running the Compose combinations
  above about 21 GiB of limits needs the VM at 26 GiB again, so the 26 GiB rule above still holds for Compose.
- **Namespaces and quotas:** one namespace per profile; its `ResourceQuota` `limits.memory` is the profile budget above (so the six sum to 25.25),
  and `requests.memory` is the `[k8s.requests]` figure in `deploy/budgets.toml`.
- **Pods:** `requests` = measured peak x 1.25 (at least 64 MiB), `limits` = the Compose `mem_limit`. Limits may overcommit up to 25.25 GiB; only requests schedule.
- **Guard:** `sum(requests) + control plane (1.0 GiB) <= MemTotal - 2.0 GiB margin`, computed by `scripts/k8s.py` from the VM size,
  because minikube reports the whole VM as allocatable. `make doctor` thresholds for the K8s VM follow in P7 (#232).
- `deploy/budgets.toml` gets a `[k8s]` section with these numbers. `scripts/budget.py` ignores it.

**Amendment (2026-12-20, M6 close-out #257; tag: executive, chosen in chat; ADR-0010 Review rule):** on minikube (2026-12-19,
25.4 GiB VM) Trino peaked at 2712 of 3072 MiB (88%), above the 85% review line; the 22 GiB run peaked at 2751 MiB (89.6%).
`trino` goes from 3072 to **3328 MiB** on Compose and K8s (`-Xmx1700m` unchanged) and the `core` budget from 6 to **6.25 GiB**
(limits 6.06). "M4 full" becomes **23.5 GiB** of budget, "M5 full" **23.75 GiB**, 0.25 GiB under the 24 GiB cap, which does not move.
The six K8s quotas now sum to **25.5 GiB**.

**Amendment (2026-12-20, M7 Kubernetes only; tag: executive, #262; ADR-0011):** the Compose rule (sum of `mem_limit` <= 24 GiB)
and the 26 GiB VM requirement are retired once M7 removes Compose. `[profiles]` remain the namespace quota limits, the VM stays at
22 GiB, and the guard is the requests rule of the 2026-12-18 amendment.

**Amendment (2026-12-22, M8; tag: executive, decision #341):** `etl` always installs `governance`, so Trino never runs
without a login. This is the one exception to the rule that a profile depends on no other optional profile.
`scripts/k8s.py` adds it to any set that has `etl`; the smallest `etl` set is `core+etl+governance` (requests 12.25 GiB
plus the 1 GiB control plane, of 19.4; quotas 19.25 GiB). The budgets are unchanged and all six profiles still fit.

**Amendment (2026-12-22, M8; tag: executive, #345):** `governance` is part of every profile set, like `core`; this
supersedes the #341 amendment's `etl` condition. Other profiles may depend on it. `scripts/k8s.py` adds both to any set,
so the smallest set is `core+governance` (requests 9.5 GiB, control plane included, of 19.4; quotas 12.25 GiB). The
budgets are unchanged and every allowed set fits: all six profiles request 15.75 GiB.

**Amendment (2026-12-25, M8; tag: executive, #430):** `core` gains the `portal` pod, the overview page: static files served by
nginx-unprivileged, memory request and limit **64 MiB**, host port **8070** (`[profiles.core]` of `deploy/ports.toml`, container
port 8080). `core`'s limits filled the 6.75 GiB quota exactly on a fresh install (6912 MiB), so the `core` budget goes to
**6.875 GiB**. The six profile quotas now sum to **26.125 GiB**, **26.625 GiB** with cert-manager. The `core` request quota
stays at 5.0 GiB, so what `make up` requires of the VM and the allowed profile sets do not change.

**Amendment (2026-12-26, M8; tag: executive, #437):** `core` gains the `polaris-console` pod (ADR-0016): memory request and
limit **64 MiB**, host port **8183**, container port 8080. It fits the existing quotas; on a fresh install `core`'s limits
then fill 6.875 GiB exactly.

**Amendment (2026-12-26, M8; tag: executive, #447):** the `portal` pod gains an `oauth2-proxy` sidecar, so that the overview
page needs a sign-in (ADR-0017): memory request and limit **64 MiB**. `core`'s limits filled the quota exactly, so the
`core` budget goes to **6.9375 GiB** and the six profile quotas sum to **26.1875 GiB**, **26.6875 GiB** with cert-manager.
The `core` request quota stays at 5.0 GiB, so what `make up` requires of the VM and the allowed profile sets do not change.

## Alternatives considered
- **Sum observed usage instead of limits**: reflects reality, but is not reproducible and cannot run before the stack is up.
- **One flat profile set (everything or nothing)**: simpler, but exceeds the 20 GiB budget by 6.5 GiB.
- **Ollama in Docker**: uniform, but CPU-only on macOS and it would consume VM budget; rejected.
- **Larger VM (28 GiB)**: leaves macOS and Claude Code about 4 GiB and swapping; rejected.

## Consequences
- Platform-engineer gets two follow-ups (#20, #21): the `make up` budget guard and the full profile-scoped `ports.toml`. Neither blocks M1
  design; both must exist before the M1 demo.
- Choosing a heavy component (metadata platform, a larger Spark executor) is now a budget decision visible in review.
- `ai` demos that need a large local model are explicitly unsupported on this hardware; the Claude API is the default path (any
  paid usage still escalates per CLAUDE.md).

## Review
Revisit after M1: replace the estimates with `docker stats` measurements, and amend this ADR if any profile exceeds its budget by
more than 15% or the combinations above no longer fit.
