# ADR-0011: Kubernetes-only deployment

- Status: accepted
- Tag: **executive** (#262, 2026-12-20)
- Date: 2026-12-20
- Deciders: executive (scope, target names, CI, demos, numbering); Staff Engineer (layout)
- Supersedes: the Compose parts of ADR-0002 and ADR-0010

## Context
M6 (#261) ran the lakehouse on both Docker Compose and minikube. Keeping both means making many changes twice. The last commit
with both is tagged `m6-compose-and-k8s`.

## Decision
1. **One deployment path: minikube.** Docker Compose is removed in M7. Docker itself stays (minikube driver, image builds).
2. **Layout.** Dockerfile contexts move to `deploy/images/<svc>/`, runtime configs to `deploy/config/<svc>/`. Charts stay in
   `deploy/k8s/`.
3. **Sources of truth.** Chart values hold images, limits and ports. A static test checks them against `IMAGES` in
   `scripts/k8s.py`, the Dockerfile `FROM` lines, `deploy/ports.toml` and `deploy/budgets.toml`. This replaces the drift test
   against `docker-compose.yml` (ADR-0010 sections 8 and 10).
4. **Cross-namespace names.** The `ExternalName` aliases come from a static service-to-profile map in `scripts/k8s.py`.
5. **RAM guard.** ADR-0010 section 7: requests plus control plane fit in the VM minus the margin, and each namespace quota is its
   `[profiles]` budget. The Compose `mem_limit` cap is retired (ADR-0002 amendment).
6. **Targets.** `make up/down/smoke/reset/doctor` drive minikube; the `k8s-*` and `smoke-*` names are removed.
   `make reset CONFIRM=yes` deletes the cluster and `.env` together (pending #263).
7. **CI.** PRs run the static chart checks. Nightly boots core and runs demo-m2 and demo-m3 on minikube. M4 and M5 demos are local.
8. **Demos.** demo-m2..m5 run on minikube, demo-m6 loses the Compose side and the parity compare, and demo-m7 is the gate.
9. **Secrets.** Unchanged (#226): `.env` is the only source and `scripts/k8s.py` renders native Secrets. Etcd encryption, which
   ADR-0010 section 5 describes but nothing implements, is decided in #263.

## Alternatives considered
- **Keep both** (#262 option b): an easy local path, but many changes are made twice.

## Consequences
- The live Compose/Kubernetes parity check is lost.
- The local loop is slower: image builds, image loads and Helm releases.
- Existing checkouts must move or regenerate the Trino TLS files (`make env`).
