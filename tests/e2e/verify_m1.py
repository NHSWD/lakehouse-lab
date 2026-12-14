"""Measurements for `make demo-m1`, run inside the code-location container (`python -` over `docker compose exec`).

Collects counts and query results only and prints them as one JSON line; tests/e2e/demo_m1.py judges them. Every
endpoint, name and credential comes from the container environment.
"""

import csv
import io
import json
import os
from urllib.parse import urlsplit

import boto3
import duckdb
import trino
from botocore.config import Config

env = os.environ
catalog, bucket = env["POLARIS_CATALOG"], env["S3_BUCKET_LANDING"]

# the gold queries: the same text runs in Trino and in DuckDB, only the catalog name differs
QUERIES = {
    "daily_revenue": "SELECT order_date, order_count, total_amount, revenue FROM {c}.gold.daily_revenue ORDER BY 1",
    "orders_by_status": "SELECT status, order_count, total_amount FROM {c}.gold.orders_by_status ORDER BY 1",
}


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def text(rows) -> list:
    return [[str(v) for v in row] for row in rows]


# landing: rows counted in the files themselves, not taken from the manifest
s3 = boto3.client(
    "s3",
    endpoint_url=env["S3_ENDPOINT"],
    region_name=env["S3_REGION"],
    aws_access_key_id=env["S3_ACCESS_KEY"],
    aws_secret_access_key=env["S3_SECRET_KEY"],
    config=Config(s3={"addressing_style": "path"}),
)


def get(key: str) -> str:
    return s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode()


manifest = json.loads(get("_manifests/orders/manifest.json"))
landing_rows = sum(len(list(csv.reader(io.StringIO(get(f["key"]))))) - 1 for f in manifest["files"])

cur = trino.dbapi.connect(host=env["TRINO_HOST"], port=int(env["TRINO_PORT"]), user="demo").cursor()


def one(sql: str) -> list:
    cur.execute(sql)
    return text(cur.fetchall())[0]


bronze_rows = one(f"SELECT count(*) FROM {catalog}.bronze.orders")[0]
silver = one(
    "SELECT count(*), count(DISTINCT order_id), sum(amount), sum(amount) FILTER (WHERE status <> 'cancelled') "
    f"FROM {catalog}.silver.orders"
)
daily = one(f"SELECT sum(order_count), sum(total_amount), sum(revenue) FROM {catalog}.gold.daily_revenue")
status = one(f"SELECT sum(order_count), sum(total_amount) FROM {catalog}.gold.orders_by_status")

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

parity = {}
for name, query in QUERIES.items():
    cur.execute(query.format(c=catalog))
    parity[name] = {"trino": text(cur.fetchall()), "duckdb": text(db.execute(query.format(c="lh")).fetchall())}

print(
    json.dumps(
        {
            "manifest": {k: manifest[k] for k in ("rows_written", "duplicates_injected", "invalid_injected")},
            "landing_rows": landing_rows,
            "bronze_rows": int(bronze_rows),
            "silver": dict(
                zip(("rows", "distinct_ids"), map(int, silver[:2]), strict=True), amount=silver[2], revenue=silver[3]
            ),
            "gold": {
                "daily_revenue": {"orders": int(daily[0]), "amount": daily[1], "revenue": daily[2]},
                "orders_by_status": {"orders": int(status[0]), "amount": status[1]},
            },
            "parity": parity,
        }
    )
)
