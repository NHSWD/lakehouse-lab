"""Data-path smoke, run inside the code-location container by scripts/smoke_etl.sh (ADR-0003 s9 proofs 3 and 4).

Raw CSV (s3a) -> Spark Connect writes an Iceberg table through Polaris -> Trino and DuckDB read the same rows.
It uses a scratch table and object and removes both. Every endpoint and name comes from the environment.
"""

import os
import sys
import uuid
from urllib.parse import urlsplit

import boto3
import duckdb
from pyspark.sql import SparkSession

sys.path.insert(0, "/opt/dagster/code")  # piped into the code-location container
from orchestration import trino_auth  # noqa: E402

env = os.environ
catalog, bucket = env["POLARIS_CATALOG"], env["S3_BUCKET_LANDING"]
name = f"smoke_{uuid.uuid4().hex[:8]}"
key = f"_smoke/{name}.csv"
table = f"{catalog}.bronze.{name}"


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def check(label: str, got: tuple, want: tuple = (2, 6)) -> None:
    if got != want:
        sys.exit(f"FAIL: {label}: expected {want}, got {got}")
    print(f"ok: {label}: rows={got[0]} sum={got[1]}")


s3 = boto3.client(
    "s3",
    endpoint_url=env["S3_ENDPOINT"],
    region_name=env["S3_REGION"],
    aws_access_key_id=env["S3_ACCESS_KEY"],
    aws_secret_access_key=env["S3_SECRET_KEY"],
)
s3.put_object(Bucket=bucket, Key=key, Body=b"id,x\n1,2.5\n2,3.5\n")
spark = None
try:
    spark = SparkSession.builder.getOrCreate()  # SPARK_REMOTE
    spark.read.csv(f"s3a://{bucket}/{key}", header=True, schema="id INT, x DOUBLE").writeTo(table).create()
    row = spark.sql(f"SELECT count(*), sum(x) FROM {table}").first()
    check("Spark Connect read s3a CSV and wrote Iceberg", (row[0], row[1]))

    cur = trino_auth.connect("svc-dagster", "smoke").cursor()
    cur.execute(f"SELECT count(*), sum(x) FROM {table}")
    check("Trino reads the Spark table", tuple(cur.fetchone()))

    endpoint = urlsplit(env["S3_ENDPOINT"])
    db = duckdb.connect()
    db.execute("LOAD httpfs; LOAD iceberg")
    db.execute(
        f"CREATE SECRET polaris (TYPE iceberg, CLIENT_ID {literal(env['POLARIS_PIPELINE_CLIENT_ID'])}, "
        f"CLIENT_SECRET {literal(env['POLARIS_PIPELINE_CLIENT_SECRET'])}, OAUTH2_SCOPE 'PRINCIPAL_ROLE:ALL', "
        f"OAUTH2_SERVER_URI {literal(env['POLARIS_URL'] + '/api/catalog/v1/oauth/tokens')})"
    )
    db.execute(
        f"CREATE SECRET s3 (TYPE s3, KEY_ID {literal(env['S3_ACCESS_KEY'])}, SECRET {literal(env['S3_SECRET_KEY'])}, "
        f"ENDPOINT {literal(endpoint.netloc)}, REGION {literal(env['S3_REGION'])}, URL_STYLE 'path', "
        f"USE_SSL {str(endpoint.scheme == 'https').lower()})"
    )
    db.execute(
        f"ATTACH {literal(catalog)} AS lh (TYPE iceberg, SECRET polaris, "
        f"ENDPOINT {literal(env['POLARIS_URL'] + '/api/catalog')}, ACCESS_DELEGATION_MODE 'none')"
    )
    got = db.execute(f"SELECT count(*), sum(x) FROM lh.bronze.{name}").fetchone()
    check("DuckDB (REST attach) reads the Spark table", got)
finally:
    if spark is not None:
        spark.sql(f"DROP TABLE IF EXISTS {table} PURGE")
    s3.delete_object(Bucket=bucket, Key=key)
