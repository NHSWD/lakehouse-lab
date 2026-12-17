"""Prometheus exporter for what has no `/metrics` of its own (ADR-0007 s6): Dagster runs and asset checks, and the
freshness, snapshot and file counts of the Iceberg tables.

Runs in the `dagster-exporter` service of the `obs` profile on a plain Python image, so it is stdlib only.
Dagster is read through its GraphQL API, Iceberg through the `$snapshots` and `$files` metadata tables of
Trino (HTTPS, as `svc-dagster`: only writers may read metadata tables, see governance/rules.py). Each source
is collected on its own interval and served from memory, so a scrape never starts a query. A source that is
down (its profile is not running) reports `lakehouse_exporter_up 0` and no series of its own.
Trino is read rarely (default every 5 minutes) and with two queries, because every query is written to the audit log.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from orchestration import trino_auth

SCHEMAS = ("bronze", "silver", "gold")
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


def render(samples: list[tuple]) -> str:
    """Prometheus text format; every metric is a gauge."""
    out = []
    for name in HELP:
        rows = [s for s in samples if s[0] == name]
        if not rows:
            continue
        out += [f"# HELP {name} {HELP[name]}", f"# TYPE {name} gauge"]
        for _, labels, value in rows:
            text = ",".join(f"{k}={json.dumps(str(v))}" for k, v in labels)
            number = int(value) if value == int(value) else value
            out.append(f"{name}{{{text}}} {number}" if text else f"{name} {number}")
    return "\n".join(out) + "\n"


def post_json(url: str, body: bytes, headers: dict, context: ssl.SSLContext | None = None) -> dict:
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=30, context=context) as r:
        return json.load(r)


def graphql(url: str, query: str, variables: dict | None = None) -> dict:
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    reply = post_json(f"{url}/graphql", body, {"Content-Type": "application/json"})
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
    url = env["DAGSTER_URL"]
    runs = graphql(url, RUNS_QUERY, {"limit": RUN_LIMIT})["runsOrError"]
    if runs["__typename"] != "Runs":
        raise RuntimeError(f"Dagster runs query answered {runs['__typename']}")
    return run_samples(runs["results"]) + check_samples(graphql(url, CHECKS_QUERY)["assetNodes"])


def trino_query(sql: str, token: str, env=os.environ) -> list[list]:
    """All rows of a statement, through Trino's REST protocol."""
    base = f"https://{env['TRINO_HOST']}:{env['TRINO_TLS_PORT']}"
    context = ssl.create_default_context(cafile=env["TRINO_CA"])
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Trino-User": trino_auth.principal("svc-dagster"),
        "X-Trino-Catalog": env["POLARIS_CATALOG"],
        "X-Trino-Source": "dagster-exporter",
    }
    reply = post_json(f"{base}/v1/statement", sql.encode(), headers, context)
    rows: list[list] = []
    while True:
        if reply.get("error"):
            raise RuntimeError(f"Trino: {reply['error'].get('message')}")
        rows += reply.get("data", [])
        if not reply.get("nextUri"):
            return rows
        req = urllib.request.Request(reply["nextUri"], headers=headers)
        with urllib.request.urlopen(req, timeout=30, context=context) as r:
            reply = json.load(r)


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
    token = trino_auth.service_token("svc-dagster", env)
    wanted = ", ".join(f"'{s}'" for s in SCHEMAS)
    listing = (
        "SELECT table_schema, table_name FROM information_schema.tables "
        f"WHERE table_type = 'BASE TABLE' AND table_schema IN ({wanted}) ORDER BY 1, 2"
    )
    tables = [(s, t) for s, t in trino_query(listing, token, env)]
    return table_samples(trino_query(table_stats_sql(tables), token, env)) if tables else []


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


def handler(sources: list[Source]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server's name)
            if self.path == "/health":
                body = "ok\n"
            elif self.path == "/metrics":
                body = render([s for source in sources for s in source.current()])
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):  # a line per scrape and health check is noise
            pass

    return Handler


def main(env=os.environ) -> None:
    sources = [
        Source("dagster", collect_dagster, float(env.get("DAGSTER_INTERVAL_SECONDS", 60))),
        Source("trino", collect_trino, float(env.get("TRINO_INTERVAL_SECONDS", 300))),
    ]
    for source in sources:
        threading.Thread(target=source.run, daemon=True).start()
    address = ("0.0.0.0", int(env["DAGSTER_EXPORTER_PORT"]))
    ThreadingHTTPServer(address, handler(sources)).serve_forever()


if __name__ == "__main__":
    main()
