# Runbook: preflight, commands, ports and demos

Day-to-day operation of the stack. Cluster details and troubleshooting are in [k8s.md](k8s.md).

## Preflight: `make doctor`

Run `make doctor` before starting the stack. It first prints one `[PASS]`/`[WARN]`/`[FAIL]` line per check (with a `fix:` hint
when not passing) for: Docker CLI, daemon (missing CLI, unreachable daemon and permission denied are told apart),
kustomize, host and daemon arch (arm64 expected; a Rosetta/x86_64 daemon fails), Docker VM memory (PASS 21-22.5 GiB as reported, the 22 GiB
Kubernetes size, or 25-27; WARN 12-21, 22.5-25 or above 27, FAIL below 12; thresholds set by ADR-0002 and ADR-0010) and host ports.

Ports come from `deploy/ports.toml`, one table per profile (`core` default, `etl`, `governance`, `bi`, `ai`, `obs`; pick with `PROFILE=` or `--profile`). Services whose ADR is pending are added when it lands. Host-native services such as Ollama (11434) sit under `[host_native.*]` and are never probed, so a running Ollama is not a conflict.

Exit codes of `python3 scripts/doctor.py`: `0` no FAIL, `1` any FAIL, `2` usage error. Under `make doctor`, GNU make reports any failing recipe as exit `2`, so use the script directly if you need to tell FAIL from a usage error. Options go through `DOCTOR_ARGS`:
`make doctor DOCTOR_ARGS="--strict"` (WARN fails too) or `DOCTOR_ARGS="--json"` (machine-readable).

`make doctor` then runs the minikube checks (`scripts/k8s.py doctor`: tools installed, free disk
in the Docker VM). With `--json` their lines go to stderr, so stdout stays valid JSON.

## Start the stack: `make up PROFILES=...`

The platform runs on minikube (ADR-0011); details and troubleshooting are in [k8s.md](k8s.md).

```sh
make deps                    # once, see below: the pinned upstream chart archives
make up PROFILES=etl,bi      # starts minikube and installs the profiles (governance always); writes .env (secrets) on a first install
make smoke PROFILES=etl,bi   # opens its own port-forwards, so run it before make forward
make forward PROFILES=etl,bi # foreground: the host ports of deploy/ports.toml
make down                    # uninstalls the releases, keeps the data volumes and the cluster
make reset CONFIRM=yes       # deletes the cluster, the data volumes and .env
```

Run `make deps` again when a pinned chart version changes ([k8s.md](k8s.md)).

`cert-manager` (the lab CA, ADR-0015), `core` and `governance` are always included, and an unknown profile is a usage error (exit 2). `make up` refuses a set of profiles above the
RAM budget of `deploy/budgets.toml` (ADR-0002). `PROFILES` accepts only `a-z 0-9 , space -`.
Like `make pr-ready PR=...`, `make up PROFILES=...` carries an argument, so it is not in the permission allow list and prompts.

### Change a host port

`deploy/ports.toml` holds the project defaults; `make forward` and the demos' port forwards read that file.

## Demos on minikube

`make demo-m1` to `make demo-m5` and `make demo-m7` run on minikube: each installs its profiles with `make up` and opens its own port
forwards, so stop `make forward` first. They need empty bronze and topic (see the runbooks); `demo-m7`
needs no cluster at all (`docs/runbooks/k8s.md`).

## M2 demo: `make demo-m2`

Runs the whole M2 pipeline (history plus two simulated days, batch, REST and stream into bronze, dbt star schema, Iceberg
maintenance, notebooks) and verifies it; see `docs/runbooks/m2.md`. `make demo-m1` is an alias; the M1 slice alone is in
`docs/runbooks/m1-slice.md`.

## M3 demo: `make demo-m3`

Starts `core` + `etl` + `governance`, runs the same pipeline behind Keycloak and TLS, logs in as each persona, and checks masks,
the row filter, hashing, `ai-agent` impersonation, the Polaris denial, SSO, the audit log, lineage and the contract and test
gates; see `docs/runbooks/m3.md`.
