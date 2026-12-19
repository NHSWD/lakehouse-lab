# Runbook: the stack on Kubernetes (M6)

The six Compose profiles as Helm releases on a one-node minikube cluster, and the check that both answer the same.
Design: `docs/adr/0010-m6-kubernetes-architecture.md`; plan: `docs/milestones/M6.md`.

## Prerequisites
- Docker Desktop VM of 22 GiB (ADR-0010 s7; `[k8s] vm_gib` in `deploy/budgets.toml`), 20 GB free on its disk, 8 CPUs.
- `minikube`, `kubectl`, `helm`, `kustomize`, `uv`; free host ports of `deploy/ports.toml`.
- Ollama on the host with the two models of `.env` (profile `ai`).
- No running Compose stack: Compose and minikube share the Docker VM. `make k8s-doctor` refuses otherwise.

## Run
```sh
make stack-lock                                  # only if agents or other worktrees share this machine
make k8s-doctor
make k8s-deps                                    # once: the pinned upstream chart archives
make k8s-up PROFILES=etl,governance,bi,ai,obs    # core is always included; writes .env if absent
make k8s-forward PROFILES=etl,governance,bi,ai,obs   # foreground, in its own terminal
make k8s-smoke PROFILES=etl,governance,bi,ai,obs
make k8s-down                                    # uninstalls the releases, keeps the data volumes and the cluster
make stack-unlock
```
The verify scripts take `STACK=k8s` and, with `governance` and `bi`, `TRINO_AUTH=oauth2 BI_SSO=true`, against the forwarded
ports: `uv run python -m tests.e2e.verify_m4` (and `verify_m5`, `verify_m6 snapshot k8s`).

## M6 demo
```sh
make k8s-reset CONFIRM=yes    # clean state: deletes the cluster and its data
make demo-m6                  # ORDERS=1000 changes the scale (default 10000)
```
In order:
1. Compose `etl,governance,bi,ai` as the Compose project `lakehouse-m6` with its own empty volumes: pipeline, `verify_m6
   snapshot compose`, then `down -v` of that project only. The volumes of the usual `lakehouse` project are not touched.
2. `make k8s-up` with all six profiles, `make k8s-smoke`, port-forwards, the same pipeline through Dagster.
3. With `STACK=k8s`: the `verify_m2` checks (reconciliation, dropped file, maintenance), the `verify_m3` gate, `verify_m4`
   (including Grafana and the RAM panels against `kubectl top`), `verify_m5`, `make eval-ai`'s live suite, `verify_m6 snapshot k8s`.
4. `verify_m6 compare` (`build/m6-parity.md`), the report `build/m6-demo-report.md`, `make k8s-down`.

After a failed check on the Kubernetes side, `uv run python -m tests.e2e.demo_m6 --from k8s` repeats steps 2 to 4 against the
existing cluster and keeps the Compose snapshot (`--keep` leaves the releases installed, `--skip-eval` leaves out the eval).

Not covered on Kubernetes: the OpenMetadata ingestion (`scripts/metadata_ingest.sh` and `openmetadata-ingestion` are Compose
only; the image has no workload in the charts), so the catalog is empty there. `verify_m2` to `verify_m5` do not need it.

## When it fails
| Symptom | Cause and fix |
|---|---|
| `a minikube cluster exists` | `make k8s-reset CONFIRM=yes` (deletes the cluster's data) |
| `bronze = landing` or `every delivery` fails | the volumes hold an earlier run; start from a clean state |
| `password authentication failed` in a bootstrap Job | the Postgres volume keeps an earlier `.env`: `make k8s-reset CONFIRM=yes` |
| a release stays `pending-install` | `helm` was killed mid-run: `make k8s-down` |
| pods `Pending`, "exceeded quota" | the namespace quota of `[k8s.requests]` in `deploy/budgets.toml` |
