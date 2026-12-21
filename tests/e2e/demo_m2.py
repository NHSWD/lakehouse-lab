"""`make demo-m2`: run the M2 pipeline through Dagster on minikube (`etl`) and judge the result.

1. produce the clickstream events, then for each simulated day (history, day 1, day 2, ...) launch the job `daily_batch`
   (batch files, shop API through dlt, clickstream sink, then `dbt build` with the SCD2 snapshot) and wait, sampling
   `kubectl top` meanwhile; the last day replays the events (at-least-once delivery)
2. check that the last run materialized every asset with lineage, that the expected dbt tests exist and passed
3. reconcile landing = bronze and bronze -> silver for every source, the star schema, Trino against DuckDB
4. run Iceberg maintenance and check files, snapshots and results; drop a file from the manifest (#89); run the sample
   notebooks in JupyterLab
5. write the report (stdout and build/m2-demo-report.md); memory is compared with ADR-0002 (reported, never a failure)

The M1 slice (orders -> bronze -> silver -> gold, Trino = DuckDB) is the first part of this run, and `make demo-m1`
runs this demo.
Needs `make up PROFILES=etl` (the Makefile target runs it) and LAKEHOUSE_ENV_FILE at .env; the port forwards are
opened for the length of the run. Stdlib only on the host.
Exit 0 = every check passed, 1 = a check or a run failed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from decimal import Decimal
from pathlib import Path

from ingestion import clickstream as clicks
from ingestion import orders as gen
from scripts import budget, gen_env
from tests.e2e import stack

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / "tests" / "e2e" / "verify_m2.py"
REPORT = ROOT / "build" / "m2-demo-report.md"
JOB = "daily_batch"
MAINTENANCE_JOB = "maintenance"
NOTEBOOKS = "/home/jupyter/work"
DEFAULT_DAYS = 2  # simulated days after the history; the SCD2 dimension needs at least one
EVENTS_PER_ORDER = 10  # 100,000 events at the default 10,000 orders
# asset -> upstream assets; the lineage from the sources to the star schema (scripts/smoke_etl.sh checks the same graph)
GRAPH = {
    "generated_orders": [],
    "landing_files": ["generated_orders"],
    "bronze_orders": ["landing_files"],
    "bronze_order_items": ["landing_files"],
    "dlt_shop_customers": [],
    "dlt_shop_products": [],
    "bronze_customers": ["dlt_shop_customers"],
    "bronze_products": ["dlt_shop_products"],
    "bronze_clickstream": [],
    "silver/orders": ["bronze_orders"],
    "silver/order_items": ["bronze_order_items"],
    "silver/customers": ["bronze_customers"],
    "silver/products": ["bronze_products"],
    "silver/clickstream": ["bronze_clickstream"],
    "gold/daily_revenue": ["silver/orders"],
    "gold/orders_by_status": ["silver/orders"],
    "gold/dim_customer": ["silver/customers"],
    "gold/dim_product": ["silver/products"],
    "gold/dim_date": ["silver/clickstream", "silver/orders"],
    "gold/fct_order_items": ["gold/dim_customer", "silver/order_items", "silver/orders"],
    "gold/fct_page_views": ["gold/dim_customer", "silver/clickstream"],
}
# dbt data tests that carry the plan's criteria, by asset check name: removing or renaming one has to be repeated here
EXPECTED_TESTS = frozenset(
    {
        "assert_dim_customer_windows_do_not_overlap",
        "assert_gold_totals_match_silver",
        "assert_silver_amounts_positive",
        "assert_silver_matches_gold_row_counts",
        "unique_orders_order_id",
        "unique_order_items_order_item_id",
        "unique_customers_customer_id",
        "unique_products_product_id",
        "unique_clickstream_event_id",
        "unique_dim_customer_dbt_scd_id",
        "unique_fct_order_items_order_item_id",
        "unique_fct_page_views_event_id",
        "unique_dim_product_product_key",
        "unique_dim_date_date_key",
    }
)
# plus at least one fact-to-dimension relationship test per dimension
RELATIONSHIP_PREFIXES = (
    "relationships_fct_order_items_customer_key",
    "relationships_fct_order_items_product_key",
    "relationships_fct_order_items_date_key",
    "relationships_fct_page_views_customer_key",
)
TOLERANCE = 0.15  # ADR-0002: amend when a profile exceeds its budget by more than this
RUN_TIMEOUT = 3000

Check = tuple[str, bool | None, str]  # name, passed (None: skipped, never a pass), detail


def result(ok: bool | None) -> str:
    return "SKIP" if ok is None else "PASS" if ok else "FAIL"


def failures(checks: list[Check]) -> list[str]:
    return [name for name, ok, _ in checks if ok is not None and not ok]


def passed(demo: str, checks: list[Check], report: Path) -> str:
    skipped = sum(ok is None for _, ok, _ in checks)
    note = f" ({skipped} check(s) skipped, not passed)" if skipped else ""
    return f"{demo} passed{note}; report: {report}"


def env_path() -> Path:
    return Path(os.environ.get("LAKEHOUSE_ENV_FILE") or ROOT / ".env").resolve()


def cluster_budget(profiles: list[str]) -> budget.Report:
    """The memory limits of the running pods of `profiles` against the ADR-0002 caps (the namespace quotas)."""
    table = budget.load_table()
    per_service = {
        service: (stack.SERVICES[service], limit, 1)
        for service, limit in on_stack("limits").items()
        if stack.SERVICES.get(service) in profiles
    }
    return budget.Report(
        list(profiles), per_service, [], int(sum(table.profiles[p] for p in profiles) * budget.GIB), table
    )


class DemoError(Exception):
    pass


def on_stack(method: str, *args, **kwargs):
    """A call on the stack backend (tests/e2e/stack.py) ; its errors are demo errors."""
    try:
        return getattr(stack.backend(()), method)(*args, **kwargs)
    except stack.StackError as e:
        raise DemoError(str(e)) from e


def output(p: subprocess.CompletedProcess, what: str) -> str:
    if p.returncode != 0:
        raise DemoError(f"{what} failed (exit {p.returncode}):\n{p.stderr.strip()[-3000:]}")
    return p.stdout


def execute(service: str, *cmd: str, stdin: str | None = None, timeout: int = 900) -> str:
    return output(on_stack("exec", service, *cmd, stdin=stdin, timeout=timeout), f"exec in {service}")


def produce(events: int) -> None:
    args = ("clickstream-producer", "--events", str(events))
    output(on_stack("run", *args, timeout=1800), "the clickstream producer")


def graphql(url: str, query: str, variables: dict | None = None) -> dict:
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.load(r)
    if res.get("errors"):
        raise DemoError(f"Dagster GraphQL: {res['errors'][0]['message']}")
    return res["data"]


def day_config(orders: int, day: int) -> dict:
    """Run config of `daily_batch` for simulated day `day`: the same fixed generator settings, only `day` changes."""
    return {
        "ops": {
            "generated_orders": {
                "config": {
                    "orders": orders,
                    "seed": gen.Config.seed,
                    "days": gen.DEFAULT_DAYS,  # fixed: other settings need a reset (immutable landing)
                    "start_date": gen.DEFAULT_START_DATE.isoformat(),
                    "day": day,
                }
            },
            "shop": {"config": {"day": day}},
        }
    }


def maintenance_config() -> dict:
    """Expire every snapshot but the last, so the demo sees the effect; orphans stay a dry run (ADR-0005 s6)."""
    config = {"snapshot_max_age_hours": 0, "retain_last": 1, "orphan_dry_run": True}
    return {"ops": {"iceberg_maintenance": {"config": config}}}


def launch(url: str, job: str, run_config: dict) -> str:
    data = graphql(url, "{ workspaceOrError { ... on Workspace { locationEntries { name } } } }")
    location = data["workspaceOrError"]["locationEntries"][0]["name"]
    params = {
        "selector": {"repositoryLocationName": location, "repositoryName": "__repository__", "jobName": job},
        "runConfigData": run_config,
    }
    query = """mutation($p: ExecutionParams!) { launchRun(executionParams: $p) {
      __typename ... on LaunchRunSuccess { run { runId } }
      ... on PythonError { message } ... on RunConfigValidationInvalid { errors { message } } } }"""
    res = graphql(url, query, {"p": params})["launchRun"]
    if res["__typename"] != "LaunchRunSuccess":
        raise DemoError(f"Dagster did not launch {job}: {res}")
    return res["run"]["runId"]


def sample(ids: dict[str, str]) -> dict[str, int]:
    """service -> bytes in use now. `ids` maps the `Name` of a ps row -> service."""
    return on_stack("memory", ids)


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
    graph = {k: sorted("/".join(d["path"]) for d in n["dependencyKeys"]) for k, n in by_key.items() if k in GRAPH}
    missing = [k for k in GRAPH if [m["runId"] for m in by_key.get(k, {}).get("assetMaterializations", [])] != [run_id]]
    tests = [c for n in nodes for c in n["assetChecksOrError"].get("checks", []) if "freshness" not in c["name"]]
    names = {c["name"] for c in tests}
    bad = [
        c["name"]
        for c in tests
        if (c["executionForLatestMaterialization"] or {}).get("runId") != run_id
        or c["executionForLatestMaterialization"]["status"] != "SUCCEEDED"
    ]
    absent = sorted(EXPECTED_TESTS - names) + [
        p for p in RELATIONSHIP_PREFIXES if not any(n.startswith(p) for n in names)
    ]
    return [
        ("Dagster lineage sources -> bronze -> silver -> gold", graph == GRAPH, f"{len(graph)} of {len(GRAPH)} assets"),
        (
            "every asset materialized by the last run",
            not missing,
            f"missing: {missing}" if missing else f"{len(GRAPH)} of {len(GRAPH)}",
        ),
        (
            "every expected dbt test is present",
            not absent,
            f"missing: {absent}"
            if absent
            else f"{len(EXPECTED_TESTS)} named, {len(RELATIONSHIP_PREFIXES)} relationships",
        ),
        ("dbt tests (asset checks) passed", bool(tests) and not bad, f"failed: {bad}" if bad else f"{len(tests)}"),
    ]


def same(a: str, b: str) -> bool:
    return Decimal(a) == Decimal(b)


def reconcile(m: dict) -> list[Check]:
    """Landing = bronze and bronze -> silver per source, the star schema and the engine parity."""
    checks: list[Check] = []
    src = m["sources"]
    for name in ("orders", "order_items"):
        s = src[name]
        man = s["manifest"]
        expected = man["rows_written"] - man["duplicates_injected"] - man["invalid_injected"]
        checks += [
            (f"{name}: landed rows = manifest", s["landing_rows"] == man["rows_written"], f"{s['landing_rows']}"),
            (
                f"{name}: bronze = landing",
                s["bronze_rows"] == s["landing_rows"],
                f"{s['bronze_rows']} / {s['landing_rows']}",
            ),
            (
                f"{name}: silver = rows_written - duplicates - invalid",
                s["silver_rows"] == expected == s["valid_rows"] and s["silver_distinct"] == s["silver_rows"],
                f"{s['silver_rows']} = {man['rows_written']} - {man['duplicates_injected']}"
                f" - {man['invalid_injected']}",
            ),
        ]
    diff = src["orders"]["diff"]
    checks.append(
        (
            "orders: silver amount and status = source rows",
            diff["differing"] == 0 and diff["source_orders"] == src["orders"]["valid_rows"],
            f"{diff['differing']} of {diff['source_orders']} orders differ"
            + (f", first {diff['first']}" if diff["first"] else ""),
        )
    )
    for name in ("customers", "products"):
        s = src[name]
        diff = s["diff"]
        checks += [
            (
                f"{name}: landed rows = manifest",
                s["landing_rows"] == s["manifest"]["rows_written"],
                f"{s['landing_rows']}",
            ),
            (
                f"{name}: bronze = landing",
                s["bronze_rows"] == s["landing_rows"],
                f"{s['bronze_rows']} / {s['landing_rows']}",
            ),
            (
                f"{name}: silver = one latest valid row per key",
                s["silver_rows"] == diff["expected"] and diff["differing"] == 0,
                f"{s['silver_rows']} rows, {diff['differing']} of {diff['expected']} differ"
                + (f", first {diff['first']}" if diff["first"] else ""),
            ),
        ]
    c = m["clickstream"]
    first, last = "E000000001", f"E{c['events']:09d}"
    checks += [
        (
            "clickstream: every produced event is in bronze",
            c["bronze_distinct"] == c["events"],
            f"{c['bronze_distinct']} distinct of {c['events']}",
        ),
        (
            "clickstream: bronze keeps every delivery (at-least-once)",
            c["bronze_rows"] - c.get("earlier_rows", 0) == c["events"] * c["deliveries"],
            f"{c['bronze_rows'] - c.get('earlier_rows', 0)} = {c['events']} x {c['deliveries']}"
            + (f", after {c['earlier_rows']} rows of earlier runs" if c.get("earlier_rows") else ""),
        ),
        (
            "clickstream: silver = bronze minus duplicates",
            c["silver_rows"] == c["silver_distinct"] == c["events"] and (c["first"], c["last"]) == (first, last),
            f"{c['silver_rows']} ({c['first']} .. {c['last']})",
        ),
    ]
    d = m["dim_customer"]
    checks += [
        (
            "dim_customer: a customer has two versions after two simulated days",
            d["with_history"] >= 1,
            f"{d['with_history']} customers with history, {d['versions']} versions",
        ),
        (
            "dim_customer: one current version per silver customer",
            d["current"] == d["customers"] == d["silver_customers"],
            f"{d['current']} current, {d['customers']} customers, silver {d['silver_customers']}",
        ),
        ("gold dimensions and facts are filled", all(n > 0 for n in m["gold_rows"].values()), str(m["gold_rows"])),
    ]
    for name, res in m["parity"].items():
        ok = bool(res["trino"]) and res["trino"] == res["duckdb"]
        detail = f"{len(res['trino'])} rows Trino, {len(res['duckdb'])} rows DuckDB"
        checks.append((f"Trino = DuckDB: {name}", ok, detail))
    return checks


def maintenance_checks(before: dict, after: dict) -> list[Check]:
    """Maintenance lowers the file count of a fragmented table, expires snapshots and changes no result."""
    b, a = before["tables"], after["tables"]
    lowered = sorted(t for t in b if t in a and a[t]["files"] < b[t]["files"])
    expired = sorted(t for t in b if t in a and a[t]["snapshots"] < b[t]["snapshots"])
    changed = sorted(t for t in b if t not in a or a[t]["rows"] != b[t]["rows"])
    fmt = ", ".join(f"{t} {b[t]['files']}->{a[t]['files']}" for t in lowered[:4])
    return [
        ("maintenance lowered the file count of a fragmented table", bool(lowered), fmt or "no table had fewer files"),
        (
            "maintenance expired snapshots",
            bool(expired),
            ", ".join(f"{t} {b[t]['snapshots']}->{a[t]['snapshots']}" for t in expired[:4]) or "none expired",
        ),
        ("row counts unchanged by maintenance", not changed, f"changed: {changed}" if changed else f"{len(b)} tables"),
        (
            "query results unchanged by maintenance",
            before["queries"] == after["queries"],
            f"{sum(len(r) for r in before['queries'].values())} result rows compared",
        ),
    ]


def drop_check(res: dict) -> Check:
    ok = res["exit"] != 0 and res["loud"] and res["restored"]
    detail = f"dropped {res['dropped']}: exit {res['exit']}, manifest restored: {res['restored']}"
    return ("#89: a file dropped from the manifest fails the bronze load loudly", ok, detail)


def memory_report(peak: dict[str, int], after: dict[str, int], rendered: budget.Report) -> list[str]:
    def mib(b: int) -> str:
        return f"{b / 2**20:.0f}"

    lines = ["| service | profile | after run MiB | peak MiB | limit MiB |", "|---|---|---|---|---|"]
    for svc, (profile, limit, _) in sorted(rendered.per_service.items(), key=lambda i: (i[1][0], i[0])):
        if svc in after:  # one-shot jobs have exited
            lines.append(f"| {svc} | {profile} | {mib(after[svc])} | {mib(peak.get(svc, 0))} | {mib(limit)} |")
    lines += ["", "| profile | peak GiB | mem_limit sum GiB | ADR-0002 budget GiB | verdict |", "|---|---|---|---|---|"]
    used_total = 0.0
    for profile in rendered.profiles:
        # governance containers are not in the demo budget
        in_budget = {s: b for s, b in peak.items() if s in rendered.per_service}
        used = sum(b for s, b in in_budget.items() if rendered.per_service[s][0] == profile) / budget.GIB
        limits = sum(lim for p, lim, _ in rendered.per_service.values() if p == profile) / budget.GIB
        limit = rendered.table.profiles[profile]
        used_total += used
        verdict = "OVER by more than 15%: amend ADR-0002" if used > limit * (1 + TOLERANCE) else "within"
        lines.append(f"| {profile} | {used:.2f} | {limits:.2f} | {limit:g} | {verdict} |")
    table = rendered.table
    governance = table.profiles["governance"]
    budgets = sum(table.profiles[p] for p in rendered.profiles)
    lines += [
        "",
        f"M3 headroom: `core+etl+governance` budgets add up to {budgets + governance:g} GiB of quota "
        "(sum of the namespace quotas) "
        f"(core+etl {budgets:g} + governance {governance:g}). Observed core+etl peak is {used_total:.2f} GiB, "
        f"so shrinking limits to the measurements would free {budgets - used_total:.2f} GiB for governance.",
    ]
    return lines


def render(orders: int, runs: list[tuple[str, float]], checks: list[Check], parity: dict, memory: list[str]) -> str:
    lines = [f"# M2 demo report ({orders} orders)", ""]
    lines += [f"- {label}: Dagster run `{run_id}`, {seconds:.0f}s" for label, (run_id, seconds) in runs]
    lines += ["", "## Checks", "", "| result | check | detail |", "|---|---|---|"]
    lines += [f"| {result(ok)} | {name} | {detail} |" for name, ok, detail in checks]
    lines += ["", "## gold.orders_by_status, Trino | DuckDB", "", "```"]
    res = parity.get("orders_by_status", {"trino": [], "duckdb": []})
    lines += [f"{' '.join(t):<40} | {' '.join(d)}" for t, d in zip(res["trino"], res["duckdb"], strict=False)]
    lines += ["```", "", "## Memory (`kubectl top`) vs ADR-0002", "", *memory, ""]
    return "\n".join(lines)


def verify(*args: str) -> dict:
    """Run verify_m2.py in the code-location container and parse its one JSON line."""
    out = execute("dagster-daemon", "python", "-", *args, stdin=VERIFY.read_text(), timeout=1800)
    return json.loads(out.splitlines()[-1])


def clickstream_rows() -> int:
    """Rows in bronze.clickstream now: take it before producing, another demo may have run on this cluster."""
    return verify("clickstream-rows")["bronze_rows"]


def measure(days: int, events: int, deliveries: int, earlier_rows: int) -> dict:
    measured = verify("measure", str(days), str(events), str(deliveries))
    measured["clickstream"]["earlier_rows"] = earlier_rows
    return measured


def run_job(url: str, job: str, config: dict, ids: dict[str, str], label: str) -> tuple[str, float, dict[str, int]]:
    started = time.monotonic()
    run_id = launch(url, job, config)
    print(f"{label}: Dagster run {run_id} launched", flush=True)
    status, peak = wait(url, run_id, ids)
    if status != "SUCCESS":
        raise DemoError(f"{label}: Dagster run {run_id} ended with {status}; see the run in the Dagster UI")
    return run_id, time.monotonic() - started, peak


def notebook_checks(ids: dict[str, str], peak: dict[str, int]) -> list[Check]:
    """Execute every sample notebook in JupyterLab; `peak` collects the memory seen meanwhile."""
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(3):
            try:
                for svc, used in sample(ids).items():
                    peak[svc] = max(used, peak.get(svc, 0))
            except DemoError:
                pass

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        return run_notebooks()
    finally:
        stop.set()
        watcher.join()


def run_notebooks() -> list[Check]:
    names = sorted(execute("jupyterlab", "sh", "-c", f"ls {NOTEBOOKS}/*.ipynb").split())
    failed = []
    for path in names:
        try:
            args = ["--to", "notebook", "--execute", "--output-dir", "/tmp/executed", path]
            execute("jupyterlab", "jupyter", "nbconvert", *args, timeout=900)
        except DemoError as e:
            failed.append(f"{path.rsplit('/', 1)[-1]}: {str(e).splitlines()[-1][:200]}")
    return [
        (
            "every sample notebook runs top to bottom",
            bool(names) and not failed,
            "; ".join(failed) or f"{len(names)} notebooks",
        )
    ]


def demo(orders: int, days: int, events: int) -> int:
    env_file = env_path()
    default = gen_env.load_ports(ROOT / "deploy" / "ports.toml")["CPORT_DAGSTER"]
    cport = gen_env.read_values(env_file.read_text()).get("CPORT_DAGSTER") or default
    url = f"http://{on_stack('address', 'dagster-webserver', cport)}/graphql"
    ps = on_stack("ps")
    ids = {c["Name"]: c["Service"] for c in ps}
    rendered = cluster_budget(["core", "etl"])
    unhealthy = sorted(c["Service"] for c in ps if c.get("Health") not in ("healthy", ""))
    checks: list[Check] = [
        (
            "every running service is healthy",
            not unhealthy,
            f"unhealthy: {unhealthy}" if unhealthy else f"{len(ps)} services",
        )
    ]

    peak: dict[str, int] = {}
    runs: list[tuple[str, tuple[str, float]]] = []
    earlier = clickstream_rows()
    for day in range(days + 1):
        if day in (0, days):  # the second delivery of the same events is the at-least-once case
            produce(events)
            print(f"day {day}: {events} clickstream events produced", flush=True)
        run_id, seconds, seen = run_job(url, JOB, day_config(orders, day), ids, f"day {day}")
        peak = {s: max(seen.get(s, 0), peak.get(s, 0)) for s in seen.keys() | peak.keys()}
        runs.append((f"day {day}" if day else "history (day 0)", (run_id, seconds)))
    deliveries = 1 if days == 0 else 2

    query = """{ assetNodes { assetKey { path } dependencyKeys { path }
      assetMaterializations(limit: 1) { runId }
      assetChecksOrError { ... on AssetChecks { checks { name
        executionForLatestMaterialization { runId status } } } } } }"""
    checks += dagster_checks(graphql(url, query)["assetNodes"], runs[-1][1][0])
    measured = measure(days, events, deliveries, earlier)
    checks += reconcile(measured)

    checks.append(drop_check(verify("drop-manifest-file")))

    before = verify("tables")
    run_id, seconds, seen = run_job(url, MAINTENANCE_JOB, maintenance_config(), ids, "maintenance")
    peak = {s: max(seen.get(s, 0), peak.get(s, 0)) for s in seen.keys() | peak.keys()}
    runs.append(("maintenance", (run_id, seconds)))
    checks += maintenance_checks(before, verify("tables"))
    checks += notebook_checks(ids, peak)

    after = sample(ids)
    peak = {s: max(after.get(s, 0), peak.get(s, 0)) for s in after.keys() | peak.keys()}
    text = render(orders, runs, checks, measured["parity"], memory_report(peak, after, rendered))
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(text)
    print(text)
    failed = failures(checks)
    if failed:
        print(f"demo-m2 FAILED: {', '.join(failed)}", file=sys.stderr)
        if any("bronze = landing" in f or "every delivery" in f for f in failed):
            print(
                "bronze or the topic hold data of an earlier run: see docs/runbooks/m2.md (clean state)",
                file=sys.stderr,
            )
        return 1
    print(passed("demo-m2", checks, REPORT))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Run and verify the M2 pipeline.")
    p.add_argument("--orders", type=int, default=gen.DEFAULT_ORDERS)
    p.add_argument("--days", type=int, default=DEFAULT_DAYS, help="simulated days after the history (default 2)")
    p.add_argument("--events", type=int, help="clickstream events (default 10 per order)")
    a = p.parse_args(argv)
    if not 1 <= a.orders <= gen.MAX_ORDERS:
        p.error(f"--orders must be in 1..{gen.MAX_ORDERS}")
    if not 1 <= a.days <= 30:
        p.error("--days must be in 1..30")
    events = a.events or min(clicks.DEFAULT_EVENTS, a.orders * EVENTS_PER_ORDER)
    if not 1 <= events <= clicks.MAX_EVENTS:
        p.error(f"--events must be in 1..{clicks.MAX_EVENTS}")
    try:
        with stack.forwarded(["etl"]):
            return demo(a.orders, a.days, events)
    except (DemoError, stack.StackError, budget.UsageError, OSError, subprocess.TimeoutExpired) as e:
        print(f"demo-m2 FAILED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
