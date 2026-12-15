"""`make demo-m1`: run the M1 slice through Dagster on a running `etl` stack and judge the result.

1. launch the `orders_pipeline` job through the Dagster webserver and wait, sampling `docker stats` meanwhile
2. check that this run materialized every asset, with lineage, that no expected dbt test is missing and that the asset
   checks (dbt tests) passed
3. reconcile landing = bronze, silver = manifest equation and source rows, gold = silver, compare Trino with DuckDB
4. write the report (stdout and build/m1-demo-report.md); memory is compared with ADR-0002 (reported, never a failure)

Needs the stack up and COMPOSE_ENV_FILES pointing at .env (the Makefile target does both). Stdlib only on the host.
Exit 0 = every check passed, 1 = a check or the run failed.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request
from decimal import Decimal
from pathlib import Path

from ingestion import orders as gen
from scripts import budget

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "deploy" / "compose" / "docker-compose.yml"
REPORT = ROOT / "build" / "m1-demo-report.md"
JOB = "orders_pipeline"
# asset -> upstream assets; the lineage from generate to gold
GRAPH = {
    "generated_orders": [],
    "landing_files": ["generated_orders"],
    "bronze_orders": ["landing_files"],
    "bronze_order_items": ["landing_files"],
    "silver/orders": ["bronze_orders"],
    "gold/daily_revenue": ["silver/orders"],
    "gold/orders_by_status": ["silver/orders"],
}
# every dbt data test of the slice, by asset check name: removing or renaming one has to be repeated here
EXPECTED_TESTS = frozenset(
    {
        "assert_gold_totals_match_silver",
        "assert_silver_amounts_positive",
        "accepted_values_orders_status___var_order_statuses_",
        "not_null_orders_amount",
        "not_null_orders_customer_id",
        "not_null_orders_order_date",
        "not_null_orders_order_id",
        "not_null_orders_order_ts",
        "not_null_orders_status",
        "unique_orders_order_id",
        "not_null_daily_revenue_order_count",
        "not_null_daily_revenue_order_date",
        "not_null_daily_revenue_revenue",
        "not_null_daily_revenue_total_amount",
        "unique_daily_revenue_order_date",
        "not_null_orders_by_status_order_count",
        "not_null_orders_by_status_status",
        "not_null_orders_by_status_total_amount",
        "unique_orders_by_status_status",
    }
)
TOLERANCE = 0.15  # ADR-0002: amend when a profile exceeds its budget by more than this
RUN_TIMEOUT = 1800
SIZES = {"B": 1, "kB": 10**3, "KiB": 2**10, "MB": 10**6, "MiB": 2**20, "GB": 10**9, "GiB": 2**30}

Check = tuple[str, bool, str]  # name, passed, detail


class DemoError(Exception):
    pass


def compose(*args: str, stdin: str | None = None, timeout: int = 600) -> str:
    argv = ["docker", "compose", "-f", str(COMPOSE), "--profile", "core", "--profile", "etl", *args]
    p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout, check=False)
    if p.returncode != 0:
        raise DemoError(f"docker compose {args[0]} failed (exit {p.returncode}):\n{p.stderr.strip()[-3000:]}")
    return p.stdout


def graphql(url: str, query: str, variables: dict | None = None) -> dict:
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.load(r)
    if res.get("errors"):
        raise DemoError(f"Dagster GraphQL: {res['errors'][0]['message']}")
    return res["data"]


def launch(url: str, orders: int) -> str:
    data = graphql(url, "{ workspaceOrError { ... on Workspace { locationEntries { name } } } }")
    location = data["workspaceOrError"]["locationEntries"][0]["name"]
    config = {
        "orders": orders,
        "seed": gen.Config.seed,
        "days": gen.DEFAULT_DAYS,  # fixed: a re-run lands nothing new; other settings need a reset (immutable landing)
        "start_date": gen.DEFAULT_START_DATE.isoformat(),
        "day": 0,
    }
    params = {
        "selector": {"repositoryLocationName": location, "repositoryName": "__repository__", "jobName": JOB},
        "runConfigData": {"ops": {"generated_orders": {"config": config}}},
    }
    query = """mutation($p: ExecutionParams!) { launchRun(executionParams: $p) {
      __typename ... on LaunchRunSuccess { run { runId } }
      ... on PythonError { message } ... on RunConfigValidationInvalid { errors { message } } } }"""
    res = graphql(url, query, {"p": params})["launchRun"]
    if res["__typename"] != "LaunchRunSuccess":
        raise DemoError(f"Dagster did not launch {JOB}: {res}")
    return res["run"]["runId"]


def parse_size(value: str) -> int:
    """`docker stats` size such as "812.4MiB" -> bytes."""
    number = value.rstrip("BkKMGi")
    return int(float(number) * SIZES[value[len(number) :]])


def sample(ids: dict[str, str]) -> dict[str, int]:
    """service -> bytes in use now. `ids` maps container name -> service."""
    argv = ["docker", "stats", "--no-stream", "--format", "{{json .}}", *ids]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    if p.returncode != 0:
        raise DemoError(f"docker stats failed: {p.stderr.strip()}")
    rows = [json.loads(line) for line in p.stdout.splitlines() if line.strip()]
    return {ids[r["Name"]]: parse_size(r["MemUsage"].split("/")[0].strip()) for r in rows}


def wait(url: str, run_id: str, ids: dict[str, str]) -> tuple[str, dict[str, int]]:
    """Poll the run until it ends; returns its status and the peak memory per service seen meanwhile."""
    query = "query($id: ID!) { runOrError(runId: $id) { ... on Run { status } } }"
    peak: dict[str, int] = {}
    deadline = time.monotonic() + RUN_TIMEOUT
    while time.monotonic() < deadline:
        for svc, used in sample(ids).items():
            peak[svc] = max(used, peak.get(svc, 0))
        status = graphql(url, query, {"id": run_id})["runOrError"]["status"]
        if status in ("SUCCESS", "FAILURE", "CANCELED"):
            return status, peak
        time.sleep(3)
    raise DemoError(f"Dagster run {run_id} did not finish within {RUN_TIMEOUT}s")


def dagster_checks(nodes: list[dict], run_id: str) -> list[Check]:
    by_key = {"/".join(n["assetKey"]["path"]): n for n in nodes}
    graph = {k: sorted("/".join(d["path"]) for d in n["dependencyKeys"]) for k, n in by_key.items()}
    missing = [k for k in GRAPH if [m["runId"] for m in by_key.get(k, {}).get("assetMaterializations", [])] != [run_id]]
    tests = [c for n in nodes for c in n["assetChecksOrError"].get("checks", [])]
    bad = [
        c["name"]
        for c in tests
        if (c["executionForLatestMaterialization"] or {}).get("runId") != run_id
        or c["executionForLatestMaterialization"]["status"] != "SUCCEEDED"
    ]
    absent = sorted(EXPECTED_TESTS - {c["name"] for c in tests})
    return [
        ("Dagster lineage generate -> bronze -> silver -> gold", graph == GRAPH, f"{len(graph)} assets"),
        (
            "every asset materialized by this run",
            not missing,
            f"missing: {missing}" if missing else f"{len(GRAPH)} of {len(GRAPH)}",
        ),
        (
            "every expected dbt test is present",
            not absent,
            f"missing: {absent}" if absent else f"{len(EXPECTED_TESTS)} expected",
        ),
        ("dbt tests (asset checks) passed", bool(tests) and not bad, f"failed: {bad}" if bad else f"{len(tests)}"),
    ]


def reconcile(m: dict, orders: int) -> list[Check]:
    man, silver = m["manifest"], m["silver"]
    landing, bronze = m["landing_rows"], m["bronze_rows"]
    expected_silver = man["rows_written"] - man["duplicates_injected"] - man["invalid_injected"]
    daily, status = m["gold"]["daily_revenue"], m["gold"]["orders_by_status"]
    diff = m["silver_diff"]

    def same(a: str, b: str) -> bool:
        return Decimal(a) == Decimal(b)

    checks = [
        (
            "landing files = manifest rows_written",
            landing == man["rows_written"],
            f"{landing} / {man['rows_written']}",
        ),
        ("bronze = landing", bronze == landing, f"{bronze} / {landing}"),
        (
            "silver = rows_written - duplicates - invalid",
            silver["rows"] == expected_silver == orders,
            f"{silver['rows']} = {man['rows_written']} - {man['duplicates_injected']} - {man['invalid_injected']}",
        ),
        ("silver order_id is unique", silver["distinct_ids"] == silver["rows"], f"{silver['distinct_ids']}"),
        (
            "silver amount and status = source rows",
            diff["differing"] == 0 and diff["source_orders"] == orders,
            f"{diff['differing']} of {diff['source_orders']} orders differ"
            + (f", first {diff['first']}" if diff["first"] else ""),
        ),
    ]
    for name, gold in (("daily_revenue", daily), ("orders_by_status", status)):
        ok = gold["orders"] == silver["rows"] and same(gold["amount"], silver["amount"])
        checks.append((f"gold.{name} totals = silver", ok, f"{gold['orders']} orders, amount {gold['amount']}"))
    checks.append(
        ("gold revenue = silver without cancelled", same(daily["revenue"], silver["revenue"]), daily["revenue"])
    )
    for name, res in m["parity"].items():
        ok = bool(res["trino"]) and res["trino"] == res["duckdb"]
        detail = f"{len(res['trino'])} rows Trino, {len(res['duckdb'])} rows DuckDB"
        checks.append((f"Trino = DuckDB: gold.{name}", ok, detail))
    return checks


def memory_report(peak: dict[str, int], after: dict[str, int], rendered: budget.Report) -> list[str]:
    def mib(b: int) -> str:
        return f"{b / 2**20:.0f}"

    lines = ["| service | profile | after run MiB | peak MiB | mem_limit MiB |", "|---|---|---|---|---|"]
    for svc, (profile, limit, _) in sorted(rendered.per_service.items(), key=lambda i: (i[1][0], i[0])):
        if svc in after:  # one-shot jobs have exited
            lines.append(f"| {svc} | {profile} | {mib(after[svc])} | {mib(peak.get(svc, 0))} | {mib(limit)} |")
    lines += ["", "| profile | peak GiB | ADR-0002 budget GiB | verdict |", "|---|---|---|---|"]
    for profile in rendered.profiles:
        used = sum(b for s, b in peak.items() if rendered.per_service[s][0] == profile) / budget.GIB
        limit = rendered.table.profiles[profile]
        verdict = "OVER by more than 15%: amend ADR-0002" if used > limit * (1 + TOLERANCE) else "within"
        lines.append(f"| {profile} | {used:.2f} | {limit:g} | {verdict} |")
    return lines


def render(orders: int, run_id: str, seconds: float, checks: list[Check], parity: dict, memory: list[str]) -> str:
    lines = [f"# M1 demo report ({orders} orders)", "", f"Dagster run `{run_id}`, {seconds:.0f}s.", ""]
    lines += ["## Checks", "", "| result | check | detail |", "|---|---|---|"]
    lines += [f"| {'PASS' if ok else 'FAIL'} | {name} | {detail} |" for name, ok, detail in checks]
    lines += ["", "## gold.orders_by_status, Trino | DuckDB", "", "```"]
    res = parity.get("orders_by_status", {"trino": [], "duckdb": []})
    lines += [f"{' '.join(t):<40} | {' '.join(d)}" for t, d in zip(res["trino"], res["duckdb"], strict=False)]
    lines += ["```", "", "## Memory (`docker stats`) vs ADR-0002", "", *memory, ""]
    return "\n".join(lines)


def demo(orders: int) -> int:
    url = f"http://{compose('port', 'dagster-webserver', '3000').strip()}/graphql"
    ps = [json.loads(line) for line in compose("ps", "--format", "json").splitlines() if line.strip()]
    ids = {c["Name"]: c["Service"] for c in ps}
    rendered = budget.check("etl", budget.load_table(), COMPOSE, budget.subprocess_runner)

    started = time.monotonic()
    run_id = launch(url, orders)
    print(f"Dagster run {run_id} launched: {orders} orders", flush=True)
    status, peak = wait(url, run_id, ids)
    seconds = time.monotonic() - started
    if status != "SUCCESS":
        raise DemoError(f"Dagster run {run_id} ended with {status}; see the run in the Dagster UI")

    query = """{ assetNodes { assetKey { path } dependencyKeys { path }
      assetMaterializations(limit: 1) { runId }
      assetChecksOrError { ... on AssetChecks { checks { name
        executionForLatestMaterialization { runId status } } } } } }"""
    checks = dagster_checks(graphql(url, query)["assetNodes"], run_id)
    script = (ROOT / "tests" / "e2e" / "verify_m1.py").read_text()
    measured = json.loads(compose("exec", "-T", "dagster-daemon", "python", "-", stdin=script).splitlines()[-1])
    checks += reconcile(measured, orders)

    after = sample(ids)
    peak = {s: max(b, peak.get(s, 0)) for s, b in after.items()}
    text = render(orders, run_id, seconds, checks, measured["parity"], memory_report(peak, after, rendered))
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(text)
    print(text)
    failed = [name for name, ok, _ in checks if not ok]
    if failed:
        print(f"demo-m1 FAILED: {', '.join(failed)}", file=sys.stderr)
        if "bronze = landing" in failed:
            print("bronze holds rows of an earlier run: see docs/runbooks/m1-slice.md (clean state)", file=sys.stderr)
        return 1
    print(f"demo-m1 passed; report: {REPORT}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Run and verify the M1 slice.")
    p.add_argument("--orders", type=int, default=gen.DEFAULT_ORDERS)
    a = p.parse_args(argv)
    if not 1 <= a.orders <= gen.MAX_ORDERS:
        p.error(f"--orders must be in 1..{gen.MAX_ORDERS}")
    try:
        return demo(a.orders)
    except (DemoError, budget.UsageError, OSError, subprocess.TimeoutExpired) as e:
        print(f"demo-m1 FAILED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
