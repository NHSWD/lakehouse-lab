# lakehouse-lab

## Preflight: `make doctor`

Run `make doctor` before starting the stack. It prints one `[PASS]`/`[WARN]`/`[FAIL]` line per check (with a `fix:` hint
when not passing) for: Docker CLI, daemon (missing CLI, unreachable daemon and permission denied are told apart),
Compose v2, host and daemon arch (arm64 expected; a Rosetta/x86_64 daemon fails), Docker VM memory (PASS 25-27 GiB as reported,
WARN 12-25 (the full M4 set may not fit) or above 27, FAIL below 12; thresholds set by ADR-0002) and host ports.

Ports come from `deploy/ports.toml`, one table per profile (`core` default, `etl`, `governance`, `bi`, `ai`, `obs`; pick with `PROFILE=` or `--profile`). Services whose ADR is pending are added when it lands. Host-native services such as Ollama (11434) sit under `[host_native.*]` and are never probed, so a running Ollama is not a conflict.

Exit codes of `python3 scripts/doctor.py`: `0` no FAIL, `1` any FAIL, `2` usage error. Under `make doctor`, GNU make reports any failing recipe as exit `2`, so use the script directly if you need to tell FAIL from a usage error. Options go through `DOCTOR_ARGS`:
`make doctor DOCTOR_ARGS="--strict"` (WARN fails too) or `DOCTOR_ARGS="--json"` (machine-readable).

### Change a host port

To move a port on your machine, edit its `PORT_<NAME>` line in `.env` (e.g. `PORT_TRINO` for the `trino` entry of
`deploy/ports.toml`) and run `make up`. Compose, `make doctor` and the smoke tests follow it.

`deploy/ports.toml` holds the project defaults. `make up` and `make env` add the port variables (and `JUPYTER_TOKEN`) a `.env`
lacks and keep the ones it has, so to take a changed default, delete that line from `.env`. Settings that carry a host address, such as
`S3_ENDPOINT` for host runs, are changed separately.

## Start the stack: `make up PROFILES=...`

`make up PROFILES=etl,bi` starts the selected Compose profiles; `core` is always included, and an unknown profile is a
usage error (exit 2). Before starting anything, `scripts/budget.py` renders the config (`docker compose config --format json`),
sums `mem_limit` of the selected services and refuses, with a per-profile breakdown, when the sum exceeds 24 GiB or when any
service has no `mem_limit` or is not in exactly one profile (ADR-0002). The budget table is `deploy/budgets.toml`; the
documented combinations in it are checked in CI by `python3 scripts/budget.py smoke`, which also validates every service of every profile (`--profile '*'`) so a misspelled profile is caught. Limits are multiplied by replicas (`scale` / `deploy.replicas`). `PROFILES` accepts only `a-z 0-9 , space -`.
Like `make pr-ready PR=...`, `make up PROFILES=...` carries an argument, so it is not in the permission allow list and prompts.

## M2 demo: `make demo-m2`

Runs the whole M2 pipeline (history plus two simulated days, batch, REST and stream into bronze, dbt star schema, Iceberg
maintenance, notebooks) and verifies it; see `docs/runbooks/m2.md`. `make demo-m1` is an alias; the M1 slice alone is in
`docs/runbooks/m1-slice.md`.

## M3 demo: `make demo-m3`

Starts `core` + `etl` + `governance`, runs the same pipeline behind Keycloak and TLS, logs in as each persona, and checks masks,
the row filter, hashing, `ai-agent` impersonation, the Polaris denial, SSO, the audit log, lineage and the contract and test
gates; see `docs/runbooks/m3.md`.
