"""Spark Connect job: Iceberg table maintenance (ADR-0005 s6).

For each table, in this order: `rewrite_data_files`, `rewrite_manifests`, `expire_snapshots`, `remove_orphan_files`.
Orphan removal passes `prefix_listing => true` and runs as `dry_run` unless the caller turns it off, so the first runs
only report what would be deleted. `older_than` for orphans is at least 24 h, so files of an in-flight write are never
touched. Maintenance and the clickstream sink never run together: the Dagster asset declares the pool `iceberg_writes`.

Environment (required): SPARK_REMOTE, POLARIS_CATALOG.
This file imports only the standard library at module level, plus `pyspark-client` when it runs.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

REQUIRED_ENV = ("SPARK_REMOTE", "POLARIS_CATALOG")
NAMESPACES = ("bronze", "silver", "gold")
MIN_ORPHAN_AGE_HOURS = 24
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass
class Options:
    """Run config of the maintenance asset."""

    namespaces: tuple[str, ...] = NAMESPACES
    tables: tuple[str, ...] = ()  # `namespace.table`; empty = every table of the namespaces
    snapshot_max_age_hours: int = 24 * 7
    retain_last: int = 5
    orphan_older_than_hours: int = MIN_ORPHAN_AGE_HOURS
    orphan_dry_run: bool = True


def settings(env: Mapping[str, str]) -> dict[str, str]:
    missing = [name for name in REQUIRED_ENV if not env.get(name)]
    if missing:
        raise SystemExit(f"missing environment variables: {', '.join(missing)}")
    return {name: env[name] for name in REQUIRED_ENV}


def check_options(opts: Options) -> None:
    if opts.orphan_older_than_hours < MIN_ORPHAN_AGE_HOURS:
        raise SystemExit(f"orphan_older_than_hours must be at least {MIN_ORPHAN_AGE_HOURS}")
    if opts.retain_last < 1 or opts.snapshot_max_age_hours < 0:
        raise SystemExit("retain_last must be >= 1 and snapshot_max_age_hours >= 0")
    for ident in (*opts.namespaces, *(p for t in opts.tables for p in t.split(".", 1))):
        if not IDENT.match(ident):
            raise SystemExit(f"invalid identifier {ident!r}")
    if any(t.count(".") != 1 for t in opts.tables):
        raise SystemExit("tables must be written namespace.table")


def timestamp_literal(now: datetime, hours: int) -> str:
    return (now.astimezone(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def statements(catalog: str, table: str, opts: Options, now: datetime) -> list[tuple[str, str]]:
    """The four CALLs for one `namespace.table`, as (procedure, sql)."""
    proc = f"{catalog}.system"
    snap = timestamp_literal(now, opts.snapshot_max_age_hours)
    orphan = timestamp_literal(now, opts.orphan_older_than_hours)
    return [
        ("rewrite_data_files", f"CALL {proc}.rewrite_data_files(table => '{table}')"),
        ("rewrite_manifests", f"CALL {proc}.rewrite_manifests('{table}')"),
        (
            "expire_snapshots",
            f"CALL {proc}.expire_snapshots(table => '{table}', older_than => TIMESTAMP '{snap}', "
            f"retain_last => {opts.retain_last})",
        ),
        (
            "remove_orphan_files",
            f"CALL {proc}.remove_orphan_files(table => '{table}', older_than => TIMESTAMP '{orphan}', "
            f"dry_run => {str(opts.orphan_dry_run).lower()}, prefix_listing => true)",
        ),
    ]


def data_files(spark, catalog: str, table: str) -> int:
    return spark.sql(f"SELECT count(*) AS n FROM {catalog}.{table}.files").first()["n"]


def snapshots(spark, catalog: str, table: str) -> int:
    return spark.sql(f"SELECT count(*) AS n FROM {catalog}.{table}.snapshots").first()["n"]


def list_tables(spark, catalog: str, opts: Options) -> list[str]:
    if opts.tables:
        return list(opts.tables)
    found = []
    for ns in opts.namespaces:
        rows = spark.sql(f"SHOW TABLES IN {catalog}.{ns}").collect()
        found += [f"{ns}.{r['tableName']}" for r in rows if not r["isTemporary"]]
    return found


def maintain(spark, catalog: str, opts: Options, now: datetime | None = None) -> dict[str, dict]:
    """Run the procedures on every table; return per table the file/snapshot counts before and after and the results."""
    check_options(opts)
    now = now or datetime.now(UTC)
    report: dict[str, dict] = {}
    for table in list_tables(spark, catalog, opts):
        entry = {
            "files_before": data_files(spark, catalog, table),
            "snapshots_before": snapshots(spark, catalog, table),
        }
        for name, sql in statements(catalog, table, opts, now):
            rows = spark.sql(sql).collect()
            entry[name] = [r.asDict() for r in rows]
        entry["files_after"] = data_files(spark, catalog, table)
        entry["snapshots_after"] = snapshots(spark, catalog, table)
        report[table] = entry
    return report


def summary(report: dict[str, dict]) -> dict:
    """Flat, loggable numbers for Dagster metadata."""
    orphans = {t: len(e["remove_orphan_files"]) for t, e in report.items() if e["remove_orphan_files"]}
    return {
        "tables": len(report),
        "files_before": sum(e["files_before"] for e in report.values()),
        "files_after": sum(e["files_after"] for e in report.values()),
        "snapshots_before": sum(e["snapshots_before"] for e in report.values()),
        "snapshots_after": sum(e["snapshots_after"] for e in report.values()),
        "orphan_files_found": sum(orphans.values()),
        "orphans_by_table": orphans,
    }


def run(env: Mapping[str, str], opts: Options | None = None) -> dict:
    cfg = settings(env)
    opts = opts or Options()
    check_options(opts)

    from pyspark.sql import SparkSession

    spark = SparkSession.builder.getOrCreate()  # SPARK_REMOTE
    try:
        report = maintain(spark, cfg["POLARIS_CATALOG"], opts)
    finally:
        spark.stop()  # releases the server-side Spark Connect session
    return {**summary(report), "orphan_dry_run": opts.orphan_dry_run}


def main() -> None:
    if len(sys.argv) != 1:
        raise SystemExit("usage: python -m spark.maintenance")
    print(" ".join(f"{k}={v}" for k, v in run(os.environ).items()))


if __name__ == "__main__":
    main()
