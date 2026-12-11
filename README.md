# lakehouse-lab

## Preflight: `make doctor`

Run `make doctor` before starting the stack. It prints one `[PASS]`/`[WARN]`/`[FAIL]` line per check (with a `fix:` hint
when not passing) for: Docker CLI, daemon (missing CLI, unreachable daemon and permission denied are told apart),
Compose v2, host and daemon arch (arm64 expected; a Rosetta/x86_64 daemon fails), Docker VM memory (PASS 22-26 GiB,
WARN 12-22 (core plus one small profile only) or above 26, FAIL below 12; thresholds set by ADR-0002) and host ports.

Ports come from `deploy/ports.toml`, one table per profile (`core` default, `etl`, `governance`, `bi`, `ai`, `obs`; pick with `PROFILE=` or `--profile`). Services whose ADR is pending are added when it lands. Host-native services such as Ollama (11434) sit under `[host_native.*]` and are never probed, so a running Ollama is not a conflict.

Exit codes of `python3 scripts/doctor.py`: `0` no FAIL, `1` any FAIL, `2` usage error. Under `make doctor`, GNU make reports any failing recipe as exit `2`, so use the script directly if you need to tell FAIL from a usage error. Options go through `DOCTOR_ARGS`:
`make doctor DOCTOR_ARGS="--strict"` (WARN fails too) or `DOCTOR_ARGS="--json"` (machine-readable).
