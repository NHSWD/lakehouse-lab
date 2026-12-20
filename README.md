# lakehouse-lab

## Preflight: `make doctor`

Run `make doctor` before starting the stack. It first prints one `[PASS]`/`[WARN]`/`[FAIL]` line per check (with a `fix:` hint
when not passing) for: Docker CLI, daemon (missing CLI, unreachable daemon and permission denied are told apart),
Compose v2, host and daemon arch (arm64 expected; a Rosetta/x86_64 daemon fails), Docker VM memory (PASS 25-27 GiB as reported,
WARN 12-25 (the full M4 set may not fit) or above 27, FAIL below 12; thresholds set by ADR-0002) and host ports.

Ports come from `deploy/ports.toml`, one table per profile (`core` default, `etl`, `governance`, `bi`, `ai`, `obs`; pick with `PROFILE=` or `--profile`). Services whose ADR is pending are added when it lands. Host-native services such as Ollama (11434) sit under `[host_native.*]` and are never probed, so a running Ollama is not a conflict.

Exit codes of `python3 scripts/doctor.py`: `0` no FAIL, `1` any FAIL, `2` usage error. Under `make doctor`, GNU make reports any failing recipe as exit `2`, so use the script directly if you need to tell FAIL from a usage error. Options go through `DOCTOR_ARGS`:
`make doctor DOCTOR_ARGS="--strict"` (WARN fails too) or `DOCTOR_ARGS="--json"` (machine-readable).

`make doctor` then runs the minikube checks (`scripts/k8s.py doctor`: tools installed, no Compose containers running, free disk
in the Docker VM). With `--json` their lines go to stderr, so stdout stays valid JSON.

## Start the stack: `make up PROFILES=...`

The platform runs on minikube (ADR-0011); details and troubleshooting are in `docs/runbooks/k8s.md`.

```sh
make deps                    # once: the pinned upstream chart archives
make up PROFILES=etl,bi      # starts minikube and installs the profiles; writes .env if absent
make smoke PROFILES=etl,bi   # opens its own port-forwards, so run it before make forward
make forward PROFILES=etl,bi # foreground: the host ports of deploy/ports.toml
make down                    # uninstalls the releases, keeps the data volumes and the cluster
make reset CONFIRM=yes       # deletes the cluster, the Compose volumes and .env
```

`core` is always included, and an unknown profile is a usage error (exit 2). `make up` refuses a set of profiles above the
RAM budget of `deploy/budgets.toml` (ADR-0002). `PROFILES` accepts only `a-z 0-9 , space -`.
Like `make pr-ready PR=...`, `make up PROFILES=...` carries an argument, so it is not in the permission allow list and prompts.

### Compose (demos only)

The demos below still run on Docker Compose: they start it with `make compose-up PROFILES=...`, and `make compose-down` stops
it (data volumes are kept). Do not run Compose and minikube at the same time: they share the Docker VM and the host ports.
`compose-up` runs `scripts/budget.py`, which renders the config (`docker compose config --format json`), sums `mem_limit` of the
selected services and refuses, with a per-profile breakdown, when the sum exceeds 24 GiB or when any service has no `mem_limit`
or is not in exactly one profile (ADR-0002). The documented combinations in `deploy/budgets.toml` are checked in CI by
`python3 scripts/budget.py smoke`, which also validates every service of every profile (`--profile '*'`) so a misspelled profile
is caught. Limits are multiplied by replicas (`scale` / `deploy.replicas`).

### Change a host port

`deploy/ports.toml` holds the project defaults; `make forward` reads that file. To move a port of the Compose stack on your
machine, edit its `PORT_<NAME>` line in `.env` (e.g. `PORT_TRINO` for the `trino` entry) and run `make compose-up`; Compose,
`make doctor` and the Compose smoke scripts follow it. `make compose-up` and `make env` add the port variables (and
`JUPYTER_TOKEN`) a `.env` lacks and keep the ones it has, so to take a changed default, delete that line from `.env`. Settings
that carry a host address, such as `S3_ENDPOINT` for host runs, are changed separately.

## M2 demo: `make demo-m2`

Runs the whole M2 pipeline (history plus two simulated days, batch, REST and stream into bronze, dbt star schema, Iceberg
maintenance, notebooks) and verifies it; see `docs/runbooks/m2.md`. `make demo-m1` is an alias; the M1 slice alone is in
`docs/runbooks/m1-slice.md`.

## M3 demo: `make demo-m3`

Starts `core` + `etl` + `governance`, runs the same pipeline behind Keycloak and TLS, logs in as each persona, and checks masks,
the row filter, hashing, `ai-agent` impersonation, the Polaris denial, SSO, the audit log, lineage and the contract and test
gates; see `docs/runbooks/m3.md`.
