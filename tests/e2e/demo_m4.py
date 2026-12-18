"""`make demo-m4`: the M4 demo on a running `etl` + `governance` + `bi` (+ `obs`) stack (issue #183).

1. run the M2 pipeline through Dagster for the history and two simulated days and reconcile every source
2. log in to Superset through Keycloak as each persona and load the sales and funnel dashboards
   (tests/e2e/test_superset_m4.py, pytest-playwright)
3. metric parity (SQL API = REST = Trino), persona tokens on the REST API, audit rows with both identities, the four
   Grafana dashboards and the RAM panel against `docker stats` (tests/e2e/verify_m4.py)
4. ingest the metadata: the Superset dashboards trace to gold in OpenMetadata
5. report: peaks from `docker stats` against ADR-0002, written to stdout and build/m4-demo-report.md

Without `obs` in --profiles (the CI subset) the Grafana and RAM checks are skipped; with it, a Grafana that is not
running fails the demo. The audit check only counts rows written while Superset ran. `--skip-pipeline` judges the data
already on the volumes: the pipeline checks need a clean state (docs/runbooks/m4.md).
Exit 0 = every check passed, 1 = a check or a run failed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from ingestion import clickstream as clicks
from ingestion import orders as gen
from scripts import budget, gen_env
from tests.e2e import demo_m2, demo_m3
from tests.e2e.demo_m2 import Check, DemoError

ROOT = Path(__file__).resolve().parents[2]
SUPERSET_TEST = ROOT / "tests" / "e2e" / "test_superset_m4.py"
REPORT = ROOT / "build" / "m4-demo-report.md"


DEFAULT_PROFILES = "etl,governance,bi,obs"


def profiles(services: set[str], requested: str = DEFAULT_PROFILES) -> list[str]:
    """The profiles the demo judges; `bi` is required, `obs` only when requested (the CI subset drops it).

    What was asked for decides, not what happens to be running: an exited Grafana must fail the demo."""
    needed = ["trino", "dagster-daemon", "keycloak", "superset", "cube"]
    obs = "obs" in requested.split(",")
    if missing := [s for s in needed + (["grafana", "prometheus"] if obs else []) if s not in services]:
        raise DemoError(f"not running: {missing}; start with make up PROFILES={requested}")
    return ["core", "etl", "governance", "bi", *(["obs"] if obs else [])]


def pipeline(env: dict, ids: dict, orders: int, days: int, events: int) -> tuple[list[Check], list]:
    cport = env.get("CPORT_DAGSTER") or gen_env.load_ports(ROOT / "deploy" / "ports.toml")["CPORT_DAGSTER"]
    url = f"http://{demo_m2.compose('port', 'dagster-webserver', str(cport)).strip()}/graphql"
    runs = []
    for day in range(days + 1):
        if day in (0, days):  # the second delivery of the same events is the at-least-once case
            demo_m2.compose("run", "--rm", "--no-deps", "clickstream-producer", "--events", str(events), timeout=1800)
            print(f"day {day}: {events} clickstream events produced", flush=True)
        run_id, seconds, _ = demo_m2.run_job(url, demo_m2.JOB, demo_m2.day_config(orders, day), ids, f"day {day}")
        runs.append((f"day {day}" if day else "history (day 0)", (run_id, seconds)))
    query = """{ assetNodes { assetKey { path } dependencyKeys { path }
      assetMaterializations(limit: 1) { runId }
      assetChecksOrError { ... on AssetChecks { checks { name
        executionForLatestMaterialization { runId status } } } } } }"""
    checks = demo_m2.dagster_checks(demo_m2.graphql(url, query)["assetNodes"], runs[-1][1][0])
    checks += demo_m2.reconcile(demo_m2.verify("measure", str(days), str(events), str(1 if days == 0 else 2)))
    return checks, runs


def run(argv: list[str], extra: dict | None = None) -> tuple[int, str]:
    env = os.environ | {"PYTHONPATH": str(ROOT)} | (extra or {})
    p = subprocess.run(argv, capture_output=True, text=True, timeout=1800, check=False, env=env, cwd=ROOT)
    print(p.stdout + p.stderr, flush=True)
    return p.returncode, p.stdout + p.stderr


def superset_check(env_file: Path) -> Check:
    code, out = run(
        [sys.executable, "-m", "pytest", str(SUPERSET_TEST), "-v", "-p", "no:cacheprovider"],
        {"LAKEHOUSE_ENV_FILE": str(env_file)},
    )
    summary = out.strip().splitlines()[-1] if out.strip() else "no output"
    return ("Superset: every persona logs in and loads the dashboards, the auditor sees none", code == 0, summary)


def metadata_checks() -> Check:
    name = "OpenMetadata: the Superset dashboards trace to gold"
    code, out = run(["sh", str(ROOT / "scripts" / "metadata_ingest.sh")])
    if code == 0:
        args = ["docker", "compose", "-f", str(demo_m2.COMPOSE)]
        args += [a for p in ("core", "etl", "governance", "bi") for a in ("--profile", p)]
        code, out = run([*args, "run", "--rm", "--no-deps", "-T", "openmetadata-ingestion", "--verify"])
    traced = [ln for ln in out.splitlines() if "Superset dashboard(s) trace to gold" in ln and ln.startswith("ok:")]
    return (name, code == 0 and bool(traced), traced[0] if traced else out.strip()[-300:])


def render(checks: list[Check], runs: list, orders: int | None, memory: list[str], ram: list[str]) -> str:
    title = f"{orders} orders" if orders else "existing data, pipeline skipped"
    lines = [f"# M4 demo report ({title})", ""]
    lines += [f"- {label}: Dagster run `{run_id}`, {seconds:.0f}s" for label, (run_id, seconds) in runs]
    lines += ["", "## Checks", "", "| result | check | detail |", "|---|---|---|"]
    lines += [f"| {'PASS' if ok else 'FAIL'} | {name} | {detail} |" for name, ok, detail in checks]
    lines += ["", "## Memory (`docker stats`) vs ADR-0002", "", *memory]
    if ram:
        lines += ["", "## Grafana RAM panel vs `docker stats`", "", ram[0], "|---|---|---|---|", *ram[1:]]
    return "\n".join(lines) + "\n"


def demo(orders: int, days: int, events: int, skip_pipeline: bool, requested: str = DEFAULT_PROFILES) -> int:
    env_file = Path(os.environ.get("COMPOSE_ENV_FILES", ROOT / ".env"))
    env = gen_env.read_values(env_file.read_text())
    demo_m2.PROFILES[:] = ["core", "etl", "governance", "bi", "obs"]
    ps = [json.loads(ln) for ln in demo_m2.compose("ps", "--format", "json").splitlines() if ln.strip()]
    active = profiles({c["Service"] for c in ps}, requested)
    ids = {c["Name"]: c["Service"] for c in ps}
    rendered = budget.check(",".join(active[1:]), budget.load_table(), demo_m2.COMPOSE, budget.subprocess_runner)
    unhealthy = sorted(c["Service"] for c in ps if c.get("Health") not in ("healthy", ""))
    checks: list[Check] = [
        (
            "every running service is healthy",
            not unhealthy,
            f"unhealthy: {unhealthy}" if unhealthy else f"{len(ps)} services",
        ),
        (
            f"budget guard: mem_limit of {'+'.join(active)} within the cap (ADR-0002)",
            rendered.ok,
            f"{rendered.total / budget.GIB:.2f} of {rendered.limit_bytes / budget.GIB:.0f} GiB",
        ),
    ]
    runs: list = []
    ram: list[str] = []
    started = time.monotonic()
    with demo_m3.Watcher(ids) as watch:
        if not skip_pipeline:
            found, runs = pipeline(env, ids, orders, days, events)
            checks += found
        superset_from = int(time.time())
        checks.append(superset_check(env_file))
        superset_to = int(time.time()) + 5  # the audit writer lands rows a moment after the query
        parts = ["parity", "rest", "audit", *(["grafana", "ram"] if "obs" in active else [])]
        minutes = int((time.monotonic() - started) / 60) + 2
        code, out = run(
            [sys.executable, "-m", "tests.e2e.verify_m4", "--env", str(env_file)]
            + ["--only", ",".join(parts), "--since-minutes", str(minutes)]
            + ["--audit-window", f"{superset_from},{superset_to}"]
        )
        lines = demo_m3.parse_lines(out)
        checks.append(demo_m3.script_checks("verify_m4", code, lines, out))
        checks += [(label, ok, "see the log") for label, ok in lines]
        ram = [ln for ln in out.splitlines() if ln.startswith("| ")]
        checks.append(metadata_checks())

    after = demo_m2.sample(ids)
    peak = {s: max(after.get(s, 0), watch.peak.get(s, 0)) for s in after.keys() | watch.peak.keys()}
    text = render(checks, runs, None if skip_pipeline else orders, demo_m3.memory_report(peak, after, rendered), ram)
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(text)
    print(text)
    failed = [name for name, ok, _ in checks if not ok]
    if failed:
        print(f"demo-m4 FAILED: {', '.join(failed)}", file=sys.stderr)
        if any("bronze = landing" in f or "every delivery" in f for f in failed):
            print("bronze or the topic hold an earlier run: see docs/runbooks/m4.md (clean state)", file=sys.stderr)
        return 1
    print(f"demo-m4 passed; report: {REPORT}")
    return 0


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("TRINO_AUTH", "oauth2")  # compose requires it; the demo runs on the governance stack
    p = argparse.ArgumentParser(description="Run and verify the M4 demo.")
    p.add_argument("--orders", type=int, default=gen.DEFAULT_ORDERS)
    p.add_argument("--days", type=int, default=demo_m2.DEFAULT_DAYS, help="simulated days after the history")
    p.add_argument("--skip-pipeline", action="store_true", help="judge the data already there")
    p.add_argument("--profiles", default=os.environ.get("PROFILES") or DEFAULT_PROFILES, help="what `make up` started")
    a = p.parse_args(argv)
    if not 1 <= a.orders <= gen.MAX_ORDERS:
        p.error(f"--orders must be in 1..{gen.MAX_ORDERS}")
    if not 1 <= a.days <= 30:
        p.error("--days must be in 1..30")
    events = min(clicks.DEFAULT_EVENTS, a.orders * demo_m2.EVENTS_PER_ORDER)
    try:
        return demo(a.orders, a.days, events, a.skip_pipeline, a.profiles)
    except (DemoError, budget.UsageError, OSError, subprocess.TimeoutExpired, KeyError) as e:
        print(f"demo-m4 FAILED: {e!r}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
