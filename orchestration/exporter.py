"""Prometheus exporter for what has no `/metrics` of its own (ADR-0007 s6): Dagster runs and asset checks, and the
freshness, snapshot and file counts of the Iceberg tables.

Runs in the `dagster-exporter` service of the `obs` profile (image in deploy/images/dagster-exporter/), with
`prometheus_client` for the exposition format and server and the `trino` client. GraphQL is one POST, so urllib.
Dagster is read through its GraphQL API, Iceberg through the `$snapshots` and `$files` metadata tables of
Trino (HTTPS, as `svc-exporter`, which may read nothing else: see governance/rules.py). Each source
is collected on its own interval and served from memory, so a scrape never starts a query. A source that is
down (its profile is not running) reports `lakehouse_exporter_up 0` and no series of its own.
Trino is read rarely (default every 5 minutes) and with one query once every table exists, because every query is
written to the audit log.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.request

import trino
from prometheus_client import CollectorRegistry, start_http_server
from prometheus_client.core import GaugeMetricFamily

from orchestration import trino_auth

# Listed here because Trino hides a table from `information_schema` unless the account has a grant on the table itself,
# and svc-exporter has grants on the metadata tables only. tests/unit/test_dashboards.py compares this with the dbt
# project.
TABLES = {
    "bronze": ("clickstream", "customers", "order_items", "orders", "products"),
    "silver": ("clickstream", "customers", "order_items", "orders", "products"),
    "gold": (
        "daily_revenue",
        "dim_customer",
        "dim_date",
        "dim_product",
        "fct_order_items",
        "fct_page_views",
        "orders_by_status",
    ),
}
# Trino's message for a table that no run has built yet
MISSING = re.compile(r"""Table '[^.']+\.(\w+)\."?(\w+)\$(?:snapshots|files)"?' does not exist""")
RUN_LIMIT = 500  # newest runs counted; the demo stack produces a handful a day

RUNS_QUERY = """query($limit: Int!) { runsOrError(limit: $limit) { __typename
  ... on Runs { results { jobName status startTime endTime } } } }"""
CHECKS_QUERY = """{ assetNodes { assetKey { path } assetChecksOrError { __typename
  ... on AssetChecks { checks { name executionForLatestMaterialization {
    status evaluation { severity } } } } } } }"""

# name -> help
HELP = {
    "lakehouse_exporter_up": "1 when the last collection of the source succeeded",
    "lakehouse_exporter_last_success_timestamp_seconds": "Time of the last successful collection",
    "lakehouse_dagster_runs": "Runs among the newest stored ones, by job and status",
    "lakehouse_dagster_last_run_timestamp_seconds": "Start of the newest run of a job",
    "lakehouse_dagster_last_run_success": "1 if the newest finished run of a job succeeded",
    "lakehouse_dagster_last_run_duration_seconds": "Duration of the newest finished run of a job",
    "lakehouse_dagster_asset_check_failed": "1 if the latest execution of the asset check failed",
    "lakehouse_table_last_commit_timestamp_seconds": "Commit time of the newest Iceberg snapshot",
    "lakehouse_iceberg_snapshots": "Snapshots kept by the table",
    "lakehouse_iceberg_data_files": "Files of the current snapshot",
    "lakehouse_iceberg_size_bytes": "Size of the files of the current snapshot",
}


def sample(name: str, value: float, **labels: str) -> tuple:
    return (name, tuple(sorted(labels.items())), float(value))


class Collector:
    """The current samples of every source as Prometheus gauge families, in the order of HELP."""

    def __init__(self, sources: list[Source]):
        self.sources = sources

    def collect(self):
        samples = [s for source in self.sources for s in source.current()]
        for name, text in HELP.items():
            rows = [s for s in samples if s[0] == name]
            if not rows:
                continue
            family = GaugeMetricFamily(name, text, labels=[k for k, _ in rows[0][1]])
            for _, labels, value in rows:
                family.add_metric([str(v) for _, v in labels], value)
            yield family


def post_json(url: str, body: bytes, headers: dict) -> dict:
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def graphql(url: str, query: str, variables: dict | None = None, token: str = "") -> dict:
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    headers = {"Content-Type": "application/json"}
    if token:  # the login proxy in front of the webserver (ADR-0013)
        headers["Dagster-Cloud-Api-Token"] = token
    reply = post_json(f"{url}/graphql", body, headers)
    if reply.get("errors"):
        raise RuntimeError(f"Dagster GraphQL: {reply['errors'][0].get('message')}")
    return reply["data"]


def run_samples(runs: list[dict]) -> list[tuple]:
    """`runs` is newest first, as Dagster returns them."""
    counts: dict[tuple[str, str], int] = {}
    started, finished, out = set(), set(), []
    for run in runs:
        job, status = run["jobName"], run["status"]
        counts[job, status] = counts.get((job, status), 0) + 1
        if job not in started and run.get("startTime"):
            started.add(job)
            out.append(sample("lakehouse_dagster_last_run_timestamp_seconds", run["startTime"], dagster_job=job))
        if job not in finished and status in ("SUCCESS", "FAILURE") and run.get("endTime"):
            finished.add(job)
            out.append(sample("lakehouse_dagster_last_run_success", status == "SUCCESS", dagster_job=job))
            seconds = run["endTime"] - run["startTime"]
            out.append(sample("lakehouse_dagster_last_run_duration_seconds", seconds, dagster_job=job))
    return out + [sample("lakehouse_dagster_runs", n, dagster_job=j, status=s) for (j, s), n in counts.items()]


def check_samples(nodes: list[dict]) -> list[tuple]:
    out = []
    for node in nodes:
        for check in node["assetChecksOrError"].get("checks", []):
            run = check.get("executionForLatestMaterialization")
            if not run:
                continue
            severity = (run.get("evaluation") or {}).get("severity") or "ERROR"
            failed = run["status"] in ("FAILED", "EXECUTION_FAILED")
            asset = "/".join(node["assetKey"]["path"])
            labels = {"asset": asset, "check": check["name"], "severity": severity}
            out.append(sample("lakehouse_dagster_asset_check_failed", failed, **labels))
    return out


def collect_dagster(env=os.environ) -> list[tuple]:
    url, token = env["DAGSTER_URL"], env.get("DAGSTER_PROXY_PASSWORD", "")
    runs = graphql(url, RUNS_QUERY, {"limit": RUN_LIMIT}, token)["runsOrError"]
    if runs["__typename"] != "Runs":
        raise RuntimeError(f"Dagster runs query answered {runs['__typename']}")
    return run_samples(runs["results"]) + check_samples(graphql(url, CHECKS_QUERY, token=token)["assetNodes"])


def table_stats_sql(tables: list[tuple[str, str]]) -> str:
    """One statement over the metadata tables of every table: (schema, table, snapshots, last commit, files, bytes)."""

    def one(schema: str, table: str) -> str:
        literal = [v.replace("'", "''") for v in (schema, table)]
        name = [v.replace('"', '""') for v in (schema, table)]
        return (
            f"SELECT '{literal[0]}', '{literal[1]}', s.n, s.latest, f.n, f.bytes FROM "
            f'(SELECT count(*) n, to_unixtime(max(committed_at)) latest FROM "{name[0]}"."{name[1]}$snapshots") s '
            f"CROSS JOIN (SELECT count(*) n, coalesce(sum(file_size_in_bytes), 0) bytes "
            f'FROM "{name[0]}"."{name[1]}$files") f'
        )

    return " UNION ALL ".join(one(s, t) for s, t in tables)


def table_samples(rows: list[list]) -> list[tuple]:
    out = []
    for schema, table, snapshots, latest, files, size in rows:
        labels = {"schema": schema, "table": table}
        out.append(sample("lakehouse_iceberg_snapshots", snapshots, **labels))
        out.append(sample("lakehouse_iceberg_data_files", files, **labels))
        out.append(sample("lakehouse_iceberg_size_bytes", size, **labels))
        if latest is not None:
            out.append(sample("lakehouse_table_last_commit_timestamp_seconds", latest, **labels))
    return out


def collect_trino(env=os.environ) -> list[tuple]:
    cursor = trino_auth.connect("svc-exporter", env, catalog=env["POLARIS_CATALOG"], source="dagster-exporter").cursor()
    return read_tables(cursor, [(s, t) for s, names in TABLES.items() for t in names])


def read_tables(cursor, tables: list[tuple[str, str]]) -> list[tuple]:
    """One statement over all `tables`; a table that does not exist (yet) is dropped and the statement run again."""
    while tables:
        try:
            cursor.execute(table_stats_sql(tables))
            return table_samples(cursor.fetchall())
        except trino.exceptions.TrinoUserError as e:
            missing = MISSING.search(e.message)
            if not missing or missing.groups() not in tables:
                raise
            tables = [t for t in tables if t != missing.groups()]
    return []


class Source:
    def __init__(self, name: str, collect, interval: float):
        self.name, self.collect, self.interval = name, collect, interval
        self.samples: list[tuple] = []
        self.up = False
        self.last_success: float | None = None

    def refresh(self) -> None:
        try:
            samples = self.collect()
        except Exception as e:  # any failure of a source must leave the exporter serving the others
            self.samples, self.up = [], False
            print(f"{self.name}: {e}", file=sys.stderr, flush=True)
            return
        self.samples, self.up, self.last_success = samples, True, time.time()

    def current(self) -> list[tuple]:
        out = [sample("lakehouse_exporter_up", self.up, source=self.name), *self.samples]
        if self.last_success:
            name = "lakehouse_exporter_last_success_timestamp_seconds"
            out.append(sample(name, self.last_success, source=self.name))
        return out

    def run(self) -> None:
        while True:
            self.refresh()
            # a source that is still starting is retried soon, not after its whole interval
            time.sleep(self.interval if self.up else min(self.interval, 30))


def main(env=os.environ) -> None:
    sources = [
        Source("dagster", collect_dagster, float(env.get("DAGSTER_INTERVAL_SECONDS", 60))),
        Source("trino", collect_trino, float(env.get("TRINO_INTERVAL_SECONDS", 300))),
    ]
    for source in sources:
        threading.Thread(target=source.run, daemon=True).start()
    registry = CollectorRegistry()
    registry.register(Collector(sources))
    server, thread = start_http_server(int(env["DAGSTER_EXPORTER_PORT"]), registry=registry)
    thread.join()


if __name__ == "__main__":
    main()
