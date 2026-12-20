# Runbook: M1 slice demo

> Superseded by `docs/runbooks/m2.md`: `make demo-m1` is now an alias of `make demo-m2`, because the Dagster job `orders_pipeline`
> runs the whole dbt project, which needs every bronze table. This page describes the M1 slice (orders to gold) it still contains.

The path: orders generator -> landing bucket -> Spark `bronze.orders` -> dbt `silver`/`gold` -> Dagster runs it all;
Trino and DuckDB read the gold tables through Polaris. Profiles `core` + `etl`, a 14 GiB `mem_limit` budget (ADR-0002).

## Prerequisites
Docker Desktop with at least 26 GiB of VM memory, `uv`, free host ports. Check with `make doctor DOCTOR_ARGS="--profile etl"`.

## Run
```sh
make sync            # once
make stack-lock      # only if agents or other worktrees share this machine
make demo-m1         # creates .env if absent, starts core+etl, runs the slice, verifies it
make compose-down            # keeps the data
make stack-unlock
```
`make demo-m1 ORDERS=1000` changes the scale (default 10000, at most 1000000). Seed, date range and 30 `days` are fixed,
so running it again lands nothing new and reloads the same bronze partitions. Landing is immutable
(`ingestion/README.md`): **another `ORDERS` value needs a reset first** (Clean state), as does a stack loaded by M1.

## What it checks
The report is printed and written to `build/m2-demo-report.md`. A failed check gives a non-zero exit.

| Check | Meaning |
|---|---|
| Dagster lineage and materialization | this run materialized all 6 assets, generate to gold |
| dbt tests | every test listed in `EXPECTED_TESTS` (`tests/e2e/demo_m2.py`) exists, and every asset check of this run passed |
| landing, bronze | rows counted in the landed files = manifest = `bronze.orders` |
| silver | `rows_written - duplicates_injected - invalid_injected`, unique `order_id` |
| silver against source | every `order_id` has the `amount` and `status` of its row in the landed files |
| gold | both gold tables add up to silver |
| Trino = DuckDB | the same gold query returns identical rows in both engines |

Memory is sampled with `docker stats` during and after the run and compared with the ADR-0002 profile budgets. It is
reported, not a failure: more than 15% over budget calls for an ADR-0002 amendment.

## Clean state
This **deletes all lakehouse data** (volumes `lakehouse_*`) and keeps `.env`:
```sh
COMPOSE_ENV_FILES="$PWD/.env" docker compose -f deploy/compose/docker-compose.yml --profile '*' down -v
make demo-m1
```
`make reset CONFIRM=yes` does the same and also deletes `.env` and the minikube cluster.

## Look around
Dagster http://127.0.0.1:3010, Spark UI http://127.0.0.1:4040, Trino on 127.0.0.1:8090:
```sh
COMPOSE_ENV_FILES="$PWD/.env" docker compose -f deploy/compose/docker-compose.yml --profile core exec trino trino
```

## When it fails
| Symptom | Cause and fix |
|---|---|
| `bronze = landing` fails | bronze keeps rows of earlier landing files; start from a clean state |
| Dagster run fails with `landing is immutable` | the bucket holds other data (other `ORDERS`, or loaded by M1); start from a clean state |
| `silver = rows_written - duplicates - invalid` fails after `--day N` | the demo expects the history only (day 0); start from a clean state |
| `password authentication failed` on start | volumes were created with another `.env`; restore it or start from a clean state |
| Dagster run ends with `FAILURE` | open the run in the Dagster UI; `docker compose ... logs dagster-daemon spark` |
| `make compose-up` refuses | over the 24 GiB budget, or a port is taken; see the message and `make doctor` |

CI runs the same demo at 1000 orders nightly in the non-required `e2e-slice` workflow (amd64); it can also be started by
hand from the Actions tab.
