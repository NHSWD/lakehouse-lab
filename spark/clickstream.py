"""Spark Connect job: Redpanda topic `clickstream` -> Iceberg `<catalog>.bronze.clickstream` (ADR-0005 s4).

Structured Streaming with `trigger(availableNow=True)`: the run reads everything between the checkpointed offsets and
the current end of the topic, in batches of at most `CLICKSTREAM_MAX_OFFSETS` records, and ends. There is no continuous
query and no sink container. The first run starts at `earliest` (the streaming default, `latest`, would skip what was
produced before it); `failOnDataLoss` stays true. The checkpoint lives in the warehouse bucket outside every table
location.

Delivery is at-least-once: Spark commits the Iceberg append and then the checkpoint, so a kill in between replays that
batch and bronze can hold duplicates (silver removes them by `event_id`). Nothing is lost.

Columns of `bronze.clickstream`: `value` (the raw JSON string), `kafka_partition`, `kafka_offset`, `kafka_timestamp`,
`_ingested_at`. No column is ever named `_partition`: it is an Iceberg metadata column and maintenance would fail.

Environment (required): SPARK_REMOTE, KAFKA_BROKERS (resolved by the Spark server), POLARIS_CATALOG,
S3_BUCKET_WAREHOUSE, REDPANDA_PASSWORD (the SASL login, sent to the server with the stream's options; ADR-0013).
Optional: CLICKSTREAM_MAX_OFFSETS (default 20000).
This file imports only the standard library at module level, plus `pyspark-client` when it runs.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

TOPIC = "clickstream"
KAFKA_USER = "kafka"  # the broker's one account (ADR-0013)
DEFAULT_MAX_OFFSETS = 20_000
REQUIRED_ENV = ("SPARK_REMOTE", "KAFKA_BROKERS", "REDPANDA_PASSWORD", "POLARIS_CATALOG", "S3_BUCKET_WAREHOUSE")
COLUMNS = "value STRING, kafka_partition INT, kafka_offset BIGINT, kafka_timestamp TIMESTAMP, _ingested_at TIMESTAMP"


def settings(env: Mapping[str, str]) -> dict[str, str]:
    missing = [name for name in REQUIRED_ENV if not env.get(name)]
    if missing:
        raise SystemExit(f"missing environment variables: {', '.join(missing)}")
    max_offsets = env.get("CLICKSTREAM_MAX_OFFSETS") or str(DEFAULT_MAX_OFFSETS)
    if not max_offsets.isdigit() or int(max_offsets) < 1:
        raise SystemExit(f"CLICKSTREAM_MAX_OFFSETS must be a positive integer, got {max_offsets!r}")
    return {
        **{name: env[name] for name in REQUIRED_ENV},
        "CLICKSTREAM_MAX_OFFSETS": max_offsets,
    }


def checkpoint_location(cfg: Mapping[str, str]) -> str:
    return f"s3a://{cfg['S3_BUCKET_WAREHOUSE']}/_checkpoints/bronze.clickstream"


def kafka_auth(password: str) -> dict[str, str]:
    """Options of the SASL login; the connection stays plaintext inside the cluster."""
    quoted = password.replace("\\", "\\\\").replace('"', '\\"')
    return {
        "kafka.security.protocol": "SASL_PLAINTEXT",
        "kafka.sasl.mechanism": "SCRAM-SHA-256",
        "kafka.sasl.jaas.config": "org.apache.kafka.common.security.scram.ScramLoginModule required "
        f'username="{KAFKA_USER}" password="{quoted}";',
    }


def drain(spark, cfg: Mapping[str, str], table: str) -> None:
    """Read the topic from the checkpoint to its current end into `table`, then return."""
    from pyspark.sql import functions as F

    spark.sql(f"CREATE TABLE IF NOT EXISTS {table} ({COLUMNS}) USING iceberg")
    stream = (
        spark.readStream.format("kafka")
        .option("kafka.bootstrap.servers", cfg["KAFKA_BROKERS"])
        .options(**kafka_auth(cfg["REDPANDA_PASSWORD"]))
        .option("subscribe", TOPIC)
        .option("startingOffsets", "earliest")
        .option("failOnDataLoss", "true")
        .option("maxOffsetsPerTrigger", cfg["CLICKSTREAM_MAX_OFFSETS"])
        .load()
        .select(
            F.col("value").cast("string").alias("value"),
            F.col("partition").alias("kafka_partition"),
            F.col("offset").alias("kafka_offset"),
            F.col("timestamp").alias("kafka_timestamp"),
            F.current_timestamp().alias("_ingested_at"),
        )
    )
    query = (
        stream.writeStream.option("checkpointLocation", checkpoint_location(cfg))
        .trigger(availableNow=True)
        .toTable(table)
    )
    query.awaitTermination()


def run(env: Mapping[str, str]) -> dict:
    """Drain the topic into bronze; used by main() and the Dagster asset."""
    cfg = settings(env)
    table = f"{cfg['POLARIS_CATALOG']}.bronze.clickstream"

    from pyspark.sql import SparkSession

    spark = SparkSession.builder.getOrCreate()  # SPARK_REMOTE
    try:
        drain(spark, cfg, table)
        row = spark.sql(
            f"SELECT count(*) AS n, count(DISTINCT kafka_partition, kafka_offset) AS d, "
            f"count(DISTINCT get_json_object(value, '$.event_id')) AS e FROM {table}"
        ).first()
    finally:
        spark.stop()  # releases the server-side Spark Connect session
    return {
        "table": table,
        "table_rows": row["n"],
        "distinct_offsets": row["d"],
        "distinct_event_ids": row["e"],
        "duplicate_rows": row["n"] - row["d"],
    }


def main() -> None:
    if len(sys.argv) != 1:
        raise SystemExit("usage: python -m spark.clickstream")
    print(" ".join(f"{k}={v}" for k, v in run(os.environ).items()))


if __name__ == "__main__":
    main()
