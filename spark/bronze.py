"""Spark Connect job: landing files (CSV or Parquet) -> Iceberg `<catalog>.bronze.<source>` (ADR-0003 s5, ADR-0005).

One loader, parameterized by a batch source (`SOURCES`: orders and order_items from CSV, customers and products from
dlt Parquet files). It reads only the files listed in the source's landing manifest, keeps every source column as a raw
string (Parquet values are cast to string, timestamps in UTC; dlt's `_dlt_*` columns are dropped) and adds
`_source_file` and `_ingested_at`. The table is partitioned by `_source_file`; the write replaces exactly the
partitions of the files read, in one Iceberg commit, so new files are appended and re-running never duplicates rows.

Landing is immutable, so the manifest only grows. The load fails loudly, before writing, when bronze holds a
`_source_file` that the manifest does not list (a truncated or replaced manifest), and after writing when bronze rows
differ from the landed rows per file.

The Dagster assets `bronze_<source>` call `run()`; `python -m spark.bronze <source>` runs it by hand (see README.md).
This file imports only the standard library at module level, plus `boto3` and `pyspark-client` when it runs.
Environment (all required): SPARK_REMOTE, POLARIS_CATALOG, S3_BUCKET_LANDING, S3_ENDPOINT, S3_REGION, S3_ACCESS_KEY,
S3_SECRET_KEY.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from typing import NamedTuple


class Source(NamedTuple):
    columns: tuple[str, ...]
    manifest_key: str
    fmt: str = "csv"  # csv or parquet


# the landing contract of ingestion/orders.py and ingestion/shop.py (unit tests keep them equal)
SOURCES = {
    "orders": Source(("order_id", "customer_id", "order_ts", "status", "amount"), "_manifests/orders/manifest.json"),
    "order_items": Source(
        ("order_item_id", "order_id", "product_id", "quantity", "unit_price"), "_manifests/order_items/manifest.json"
    ),
    "customers": Source(
        ("customer_id", "name", "email", "phone", "address", "updated_at"),
        "_manifests/customers/manifest.json",
        "parquet",
    ),
    "products": Source(
        ("product_id", "name", "category", "price", "updated_at"), "_manifests/products/manifest.json", "parquet"
    ),
}
REQUIRED_ENV = (
    "SPARK_REMOTE",
    "POLARIS_CATALOG",
    "S3_BUCKET_LANDING",
    "S3_ENDPOINT",
    "S3_REGION",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
)


def settings(env: Mapping[str, str]) -> dict[str, str]:
    missing = [name for name in REQUIRED_ENV if not env.get(name)]
    if missing:
        raise SystemExit(f"missing environment variables: {', '.join(missing)}")
    return {name: env[name] for name in REQUIRED_ENV}


def expected_rows(manifest: dict, bucket: str) -> dict[str, int]:
    """s3a URI -> row count of every file in the manifest; rejects an empty or inconsistent manifest."""
    expected = {f"s3a://{bucket}/{f['key']}": f["rows"] for f in manifest["files"]}
    if not expected:
        raise ValueError("landing manifest lists no files")
    if len(expected) != len(manifest["files"]) or sum(expected.values()) != manifest["rows_written"]:
        raise ValueError("landing manifest is inconsistent: file list does not add up to rows_written")
    return expected


def check_counts(expected: dict[str, int], actual: dict[str, int], stage: str) -> None:
    bad = sorted(k for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k))
    if bad:
        first = bad[0]
        raise ValueError(
            f"{stage}: {len(bad)} file(s) differ from the manifest, first {first}: "
            f"expected {expected.get(first)} rows, got {actual.get(first)}"
        )


def read_manifest(cfg: dict[str, str], source: Source) -> dict:
    import boto3
    from botocore.config import Config

    s3 = boto3.client(
        "s3",
        endpoint_url=cfg["S3_ENDPOINT"],
        region_name=cfg["S3_REGION"],
        aws_access_key_id=cfg["S3_ACCESS_KEY"],
        aws_secret_access_key=cfg["S3_SECRET_KEY"],
        config=Config(s3={"addressing_style": "path"}),
    )
    return json.loads(s3.get_object(Bucket=cfg["S3_BUCKET_LANDING"], Key=source.manifest_key)["Body"].read())


def check_manifest_covers(held: set[str], expected: dict[str, int]) -> None:
    """Fail when bronze holds a file the manifest no longer lists."""
    stale = sorted(held - expected.keys())
    if stale:
        raise ValueError(
            f"bronze holds {len(stale)} file(s) missing from the landing manifest, first {stale[0]}: "
            "landing is immutable, so the manifest is truncated or was replaced; restore it, or run "
            "`make reset CONFIRM=yes` and load again"
        )


def load(spark, table: str, source: Source, expected: dict[str, int]) -> int:
    """Append the listed files to `table` (replacing earlier loads of them); returns the total rows."""
    from pyspark.sql import functions as F

    def per_file(df) -> dict[str, int]:
        return {r["_source_file"]: r["count"] for r in df.groupBy("_source_file").count().collect()}

    if source.fmt == "parquet":
        spark.conf.set("spark.sql.session.timeZone", "UTC")  # timestamps become strings in UTC
        raw = spark.read.parquet(*expected).select(*(F.col(c).cast("string").alias(c) for c in source.columns))
    else:
        raw = spark.read.csv(
            list(expected),
            schema=", ".join(f"{c} STRING" for c in source.columns),
            header=True,
            enforceSchema=False,  # fail on a header that does not match the column order
            mode="FAILFAST",
        )
    source_df = raw.withColumn("_source_file", F.input_file_name()).withColumn("_ingested_at", F.current_timestamp())
    check_counts(expected, per_file(source_df), "landing read")

    columns = ", ".join(f"{c} STRING" for c in (*source.columns, "_source_file"))
    spark.sql(
        f"CREATE TABLE IF NOT EXISTS {table} ({columns}, _ingested_at TIMESTAMP) "
        "USING iceberg PARTITIONED BY (_source_file)"
    )
    held = {r["_source_file"] for r in spark.table(table).select("_source_file").distinct().collect()}
    check_manifest_covers(held, expected)
    source_df.writeTo(table).overwritePartitions()

    bronze = spark.table(table)
    check_counts(expected, per_file(bronze), "bronze")  # whole table: every row comes from a listed file
    return bronze.count()


def run(env: Mapping[str, str], name: str) -> dict:
    """Load the files of the landing manifest of source `name` into bronze; used by main() and the Dagster assets."""
    if name not in SOURCES:
        raise SystemExit(f"unknown source {name!r}; one of {', '.join(SOURCES)}")
    source = SOURCES[name]
    cfg = settings(env)
    expected = expected_rows(read_manifest(cfg, source), cfg["S3_BUCKET_LANDING"])
    table = f"{cfg['POLARIS_CATALOG']}.bronze.{name}"

    from pyspark.sql import SparkSession

    spark = SparkSession.builder.getOrCreate()  # SPARK_REMOTE
    try:
        total = load(spark, table, source, expected)
    finally:
        spark.stop()  # releases the server-side Spark Connect session
    return {"table": table, "files": len(expected), "landing_rows": sum(expected.values()), "table_rows": total}


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(f"usage: python -m spark.bronze <{'|'.join(SOURCES)}>")
    print(" ".join(f"{k}={v}" for k, v in run(os.environ, sys.argv[1]).items()))


if __name__ == "__main__":
    main()
