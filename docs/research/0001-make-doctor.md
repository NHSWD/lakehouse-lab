# 0001 - `make doctor` preflight (Docker, RAM, arch, ports)

Date: 2026-12-11. Author: researcher. Status: input for the M0 proof task.
Labels: **[V]** verified locally on this machine, **[I]** inference or upstream-default knowledge, not re-fetched today (re-check before relying on it).

## Question
How should a stdlib-only Python `doctor` read Docker facts, detect arch, judge RAM, and check free ports on an M1 Max 32 GB with Docker Desktop? What exit-code and output conventions should it follow?

## 1. Docker daemon facts (stdlib)
Local env [V]: Docker CLI 29.10.1, Docker Desktop, context `desktop-linux`, Python 3 `platform.machine()` = `arm64`.
- Use `subprocess.run(["docker","info","--format","{{json .}}"], capture_output=True, text=True, timeout=15)` and `json.loads(stdout)`.
- Fields [V]: `MemTotal` = **bytes** of the Docker VM (25168130048 = 23.4 GiB, the "24 GB" VM). `Architecture` = `aarch64` (uname style, not `arm64`; also `x86_64` for Intel/Rosetta). `OSType` = `linux`. `ServerVersion` = `29.10.1`. `NCPU` = 8. `OperatingSystem` = `Docker Desktop`. `ClientInfo.Context`, `ClientInfo.Arch` (= `arm64`, the CLI, not the daemon).
- **Pitfall [V]: on failure the CLI still prints a JSON blob with zeroed fields** (`MemTotal:0`, `Architecture:""`) on stdout, and with `--format '{{.MemTotal}}'` prints `0`. Always check the return code first; never treat `MemTotal==0` as a real value. `ServerErrors` is only present when the daemon answered with errors (it is `None` on a healthy daemon [V]).
- Distinguishing failures:
  | State | How to detect | Verified |
  |---|---|---|
  | CLI missing | `shutil.which("docker") is None` (or `FileNotFoundError` from `subprocess`) | [I] standard |
  | Daemon not running / socket absent | rc=1, stderr contains `failed to connect to the docker API at unix://...` and `no such file or directory` or `connection refused`; Docker Desktop stopped usually gives the same text | [V] (simulated with `-H unix:///nonexistent`) |
  | Permission denied | rc=1, stderr contains `permission denied while trying to connect to the docker API at unix://...` | [V] (simulated with a mode-000 socket) |
  | Hung daemon | `subprocess.TimeoutExpired` | [I] |
  Match on lowercase substrings `permission denied` first, then `cannot connect`/`failed to connect`/`no such file`/`connection refused`; fall back to "daemon unreachable" and print raw stderr. Wording differs across CLI versions, so keep the raw stderr in the message.
- Run with `env` unchanged so `DOCKER_HOST`/`DOCKER_CONTEXT` are honoured; show the context name in output.
- Also cheap and useful [I]: `docker compose version --short` (Compose v2 is required) via a separate call; local plugin shows v5.8.1 [V].

## 2. Host arch and Rosetta
- `platform.machine()` returns `arm64` on native macOS Apple Silicon [V]. Under a Rosetta-translated Python (x86_64 build, or run via `arch -x86_64`) it returns `x86_64` even on an M1 [I, well-known]. To see the real hardware, run `sysctl -n hw.optional.arm64` (prints `1` on Apple Silicon even under Rosetta) and `sysctl -n sysctl.proc_translated` (`1` if the current process is translated; the key is absent/0 otherwise) [I]. `uname -m` also lies under `arch -x86_64`.
- Docker side: `Architecture` of `aarch64` means an arm64 VM [V]. `x86_64` on an arm64 host means Docker Desktop is set to emulate/Intel build or an Intel-only install: FAIL (images would run under QEMU/Rosetta, slow and memory hungry) [I].
- Suggested logic: normalise (`aarch64`->`arm64`, `amd64`->`x86_64`). PASS if host arm64 and daemon arm64. FAIL if host hardware is arm64 but daemon x86_64, or Python is translated (message: "Python runs under Rosetta; install native arm64 Python"). If host is not arm64 at all (CI, Linux): WARN only ("unsupported target, project is arm64-first"), so CI can still run unit tests.

## 3. RAM thresholds (Docker VM allocation, from `MemTotal`)
Master plan: VM ~24 GB, running profile <= ~20 GB of 32 GB host. Current VM = 23.4 GiB [V] (Docker Desktop rounds to its slider value; compare in GiB).
| Result | Rule (GiB of `MemTotal`) | Rationale [I] |
|---|---|---|
| PASS | >= 22 and <= 26 | ~24 GB target, small tolerance for VM overhead |
| WARN | 12 <= x < 22 | Enough for `core` (+ one profile) only; message names which profiles are unsafe |
| WARN | > 26 | Leaves host under 6 GB; macOS + IDE + Claude Code will swap |
| FAIL | < 12 | `core` alone (SeaweedFS+Polaris+Trino+Postgres) is unlikely to be stable |
Also WARN if host RAM (`sysctl -n hw.memsize`, bytes) is not >= 32 GiB-ish (>= 31 GiB allowing for reporting). Make thresholds module constants/env-overridable; ADR-0002 (RAM budget) should own the final numbers. Doctor reports allocation only; it cannot see live usage (use `docker stats --no-stream` later).

## 4. Port checking on macOS
Findings [V] from local experiments (Python 3, macOS):
- Plain `bind()` (no SO_REUSEADDR) is the right probe: it fails (errno 48, EADDRINUSE) if any socket holds the port, including Docker Desktop's published ports (`com.docker.backend` listens on `*:PORT`) and IPv6-only listeners.
- **SO_REUSEADDR is a pitfall on macOS/BSD**: with it, binding `0.0.0.0` or `::` succeeds even while a `127.0.0.1` listener holds the port (false "free"). Do not set it.
- Bind to `127.0.0.1` alone misses wildcard-vs-specific cases less than expected but IPv6 is independent: a listener on `::1` (v6only) is invisible to a v4 bind (`127.0.0.1` and `0.0.0.0` reported free), and `connect_ex(("127.0.0.1",p))` to it returns 61 (refused). So probe **both** families.
- Recommended probe: for each port, `bind` on `("0.0.0.0",p)` AND `("::",p)` (IPv6 skipped if `socket.has_ipv6` false or `EAFNOSUPPORT`/`EADDRNOTAVAIL`), no SO_REUSEADDR, close immediately. Busy if either raises EADDRINUSE. Treat `EACCES` as "cannot probe" (WARN). Optionally add a `connect_ex` to 127.0.0.1 as a secondary signal, but connect misses listeners bound to a non-loopback address and can be fooled by firewalls.
- To name the owner: `lsof -nP -iTCP:<port> -sTCP:LISTEN` (works unprivileged for own processes; Docker Desktop shows as `com.docke`) [V]. Good WARN/FAIL hint; make it best-effort.
- Self-conflict: if the lab's own stack is already up, its ports are busy. Doctor should detect compose project containers (`docker ps --filter label=com.docker.compose.project=<name>`) and report "in use by this stack" as PASS/INFO, not FAIL [I].
- **macOS host conflicts [V locally]**: `ControlCenter` (AirPlay Receiver) listens on `*:5000` and `*:7000`; avoid 5000/7000 or tell users to disable AirPlay Receiver. Other local Docker stacks here use 54321-54327, 3001; the user may run unrelated stacks, so report owner, do not auto-fix.

Default host ports of upstream images [I; from upstream docs/memory, re-verify when each service lands]:
| Service | Upstream default(s) | Conflict |
|---|---|---|
| SeaweedFS master / volume / filer / S3 | 9333 / 8080 / 8888 / 8333 | volume 8080, filer 8888 |
| Polaris | 8181 API, 8182 mgmt | none |
| Trino | 8080 | 8080 |
| Spark UI / master UI / master RPC / history | 4040 / 8080 / 7077 / 18080 | 8080 |
| Dagster webserver | 3000 | 3000 |
| Keycloak | 8080 (HTTP), 8443, 9000 mgmt | 8080 |
| Superset | 8088 | none |
| JupyterLab | 8888 | filer 8888 |
| Postgres | 5432 | local Postgres/Supabase (54322 here, fine) |
| Prometheus / Grafana | 9090 / 3000 | Grafana 3000 vs Dagster |
| Redpanda Kafka / admin / schema reg. / proxy / Console | 9092 / 9644 / 8081 / 8082 / 8080 | Console 8080, SR 8081 |
| OpenMetadata UI / admin | 8585 / 8586 | none |
| DataHub frontend / GMS | 9002 / 8080 | GMS 8080 |
| Ollama | 11434 | none |
| Chainlit / Streamlit | 8000 / 8501 | none |

Suggested conflict-free host assignment (containers keep internal defaults; only the host side of `ports:` changes; bind `127.0.0.1` only). Proposal for ADR-0002/platform-engineer, not decided:
| Block | Host ports |
|---|---|
| Storage | SeaweedFS master 9333, volume 9340 (internal 8080), filer 8889 (internal 8888), S3 8333 |
| Catalog/query | Polaris 8181 (+8182), Trino 8090 (internal 8080), Spark UI 4040, Spark master UI 8091, history 18080 |
| Orchestration/BI | Dagster 3010, Superset 8088, JupyterLab 8888 (filer moved off it), Postgres 5432 |
| Identity | Keycloak 8180 (internal 8080) |
| Streaming | Redpanda Kafka 19092 (external listener), admin 9644, schema registry 8081, Console 8092 |
| Obs | Prometheus 9090, Grafana 3030 |
| Metadata | OpenMetadata 8585/8586, or DataHub 9002 / GMS 8093 |
| AI | Ollama 11434, Chainlit 8000, Streamlit 8501 |
Avoid 5000, 7000 (AirPlay), and 80/443. Keep the table as a single data file (e.g. `deploy/ports.toml` or a Python dict) read by both compose `.env` generation and doctor, so there is one source of truth [I]. Doctor should check only the ports of the selected profile(s) (`PROFILES=core,...`), default `core`.

## 5. CLI conventions
- Per-check line: `[PASS] docker daemon reachable (29.10.1, ctx desktop-linux)`; `[WARN] ...`; `[FAIL] ...` plus an indented one-line `fix:` hint. ASCII tags; colour only if `sys.stdout.isatty()` and `NO_COLOR` unset. Summary line `doctor: 6 passed, 1 warning, 1 failed`.
- Exit codes: `0` all PASS (WARN allowed by default), `1` any FAIL, `2` usage/internal error (argparse already uses 2). Flag `--strict` makes WARN exit 1. Do not use many distinct codes; the Makefile only needs zero/non-zero. This mirrors `brew doctor` (non-zero on warnings) loosely, but `flutter doctor`/`npm doctor` lean the same way: [I].
- `--json` outputs `{"checks":[{"id","status","message","fix"}],"summary":{...}}` for QA/CI to assert on. Stdlib only, no third-party deps (ADR-0001 consistency to be confirmed by dev).
- Every check must be a pure function taking injected inputs (subprocess runner, socket factory, platform) so unit tests run without Docker; only one smoke test hits the real daemon. Subprocess calls need timeouts; send stderr to the message, never crash with a traceback.

## Recommendation for the dev agent
1. Implement checks: `docker_cli`, `docker_daemon` (3 failure modes), `docker_compose`, `arch` (host, python translation, daemon), `ram` (VM MemTotal in GiB, host `hw.memsize`), `ports` (profile-scoped, dual-family bind, no SO_REUSEADDR, lsof hint).
2. Use the section 3 thresholds as constants flagged "pending ADR-0002".
3. Use the section 4 port table as a placeholder `ports` data structure; do not hardcode in the check logic.
4. Exit 0/1/2 with `--strict` and `--json`; `make doctor` calls `python3 -I scripts/doctor.py` or equivalent.

## Open unknowns
- Exact Docker CLI error strings on other versions/Linux (only Docker 29.10.1 on macOS tested; "not running" was simulated with a missing socket, Docker Desktop actually quit was not tested to avoid disrupting other running containers).
- Upstream default ports in section 4 are from memory/not re-fetched; confirm per image tag when services are added.
- Final RAM thresholds and profile-to-port mapping belong to ADR-0002 (Staff Engineer/Architect decision).
- Whether CI (Linux runners) should run doctor at all, or only unit tests.
- Whether doctor should read the actual Docker Desktop setting (`~/Library/Group Containers/group.com.docker/settings-store.json`, `memoryMiB`) as a cross-check [I, unverified]; `MemTotal` is simpler and sufficient.

## Sources
Local experiments 2026-12-11 (Docker CLI/Engine 29.10.1, Docker Desktop, macOS arm64) are the only verified evidence. Reference URLs below were NOT fetched in this session ([I]):
- https://docs.docker.com/reference/cli/docker/system/info/
- https://developer.apple.com/documentation/apple-silicon/about-the-rosetta-translation-environment
- https://docs.python.org/3/library/socket.html
- https://no-color.org/
- Upstream port docs: SeaweedFS wiki, Polaris, Trino, Redpanda, Keycloak, Superset, Grafana, OpenMetadata, DataHub, Ollama (per-service docs, to verify when added).
