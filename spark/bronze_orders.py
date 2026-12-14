"""Spark Connect job: landing CSV files -> Iceberg `<catalog>.bronze.orders` (ADR-0003 s5).

Reads only the files listed in the landing manifest (older runs can leave stale files under `orders/`), keeps every
source column as a raw string and adds `_source_file` and `_ingested_at`. The table is partitioned by `_source_file`,
and the write replaces exactly the partitions of the files read, in one Iceberg commit: new files are appended and
re-running the job never duplicates rows. Rows from files that are no longer in the manifest stay.

The Dagster asset `bronze_orders` calls `run()`; `python -m spark.bronze_orders` runs it by hand (see README.md).
This file imports only the standard library at module level, plus `boto3` and `pyspark-client` when it runs.
Environment (all required): SPARK_REMOTE, POLARIS_CATALOG, S3_BUCKET_LANDING, S3_ENDPOINT, S3_REGION, S3_ACCESS_KEY,
S3_SECRET_KEY.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

# the landing contract of ingestion/orders.py (a unit test keeps the two equal)
COLUMNS = ("order_id", "customer_id", "order_ts", "status", "amount")
MANIFEST_KEY = "_manifests/orders/manifest.json"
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


def read_manifest(cfg: dict[str, str]) -> dict:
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
    return json.loads(s3.get_object(Bucket=cfg["S3_BUCKET_LANDING"], Key=MANIFEST_KEY)["Body"].read())


def load(spark, table: str, expected: dict[str, int]) -> int:
    """Append the listed files to `table` (replacing earlier loads of them); returns the total rows."""
    from pyspark.sql import functions as F

    def per_file(df) -> dict[str, int]:
        return {r["_source_file"]: r["count"] for r in df.groupBy("_source_file").count().collect()}

    source = (
        spark.read.csv(
            list(expected),
            schema=", ".join(f"{c} STRING" for c in COLUMNS),
            header=True,
            enforceSchema=False,  # fail on a header that does not match the column order
            mode="FAILFAST",
        )
        .withColumn("_source_file", F.input_file_name())
        .withColumn("_ingested_at", F.current_timestamp())
    )
    check_counts(expected, per_file(source), "landing read")

    columns = ", ".join(f"{c} STRING" for c in (*COLUMNS, "_source_file"))
    spark.sql(
        f"CREATE TABLE IF NOT EXISTS {table} ({columns}, _ingested_at TIMESTAMP) "
        "USING iceberg PARTITIONED BY (_source_file)"
    )
    source.writeTo(table).overwritePartitions()

    bronze = spark.table(table)
    check_counts(expected, per_file(bronze.where(F.col("_source_file").isin(list(expected)))), "bronze")
    return bronze.count()


def run(env: Mapping[str, str]) -> dict:
    """Load the files of the landing manifest into bronze; used by main() and the Dagster asset."""
    cfg = settings(env)
    expected = expected_rows(read_manifest(cfg), cfg["S3_BUCKET_LANDING"])
    table = f"{cfg['POLARIS_CATALOG']}.bronze.orders"

    from pyspark.sql import SparkSession

    spark = SparkSession.builder.getOrCreate()  # SPARK_REMOTE
    try:
        total = load(spark, table, expected)
    finally:
        spark.stop()  # releases the server-side Spark Connect session
    return {"table": table, "files": len(expected), "landing_rows": sum(expected.values()), "table_rows": total}


def main() -> None:
    print(" ".join(f"{k}={v}" for k, v in run(os.environ).items()))


if __name__ == "__main__":
    main()
