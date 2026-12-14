"""Measurements for `make demo-m1`, run inside the code-location container (`python -` over `docker compose exec`).

Collects counts, differences and query results only and prints them as one JSON line; tests/e2e/demo_m1.py judges
them. Every endpoint, name and credential comes from the container environment. Module level is stdlib only, so the unit
tests can import the helpers on the host.
"""

import csv
import io
import json
import os
from collections.abc import Iterable
from decimal import Decimal
from urllib.parse import urlsplit

# the gold queries: the same text runs in Trino and in DuckDB, only the catalog name differs
QUERIES = {
    "daily_revenue": "SELECT order_date, order_count, total_amount, revenue FROM {c}.gold.daily_revenue ORDER BY 1",
    "orders_by_status": "SELECT status, order_count, total_amount FROM {c}.gold.orders_by_status ORDER BY 1",
}


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def text(rows) -> list:
    return [[str(v) for v in row] for row in rows]


def read_landing(bodies: Iterable[str], valid_orders: int) -> tuple[int, dict[str, tuple[str, str]]]:
    """Rows in the landed CSV files, and the valid source orders: order_id -> (amount, status).

    The generator numbers valid orders 1..valid_orders and its invalid rows above them; duplicates are exact copies.
    """
    rows, source, last = 0, {}, f"O{valid_orders:010d}"
    for body in bodies:
        for row in csv.DictReader(io.StringIO(body)):
            rows += 1
            if row["order_id"] <= last:
                source[row["order_id"]] = (row["amount"], row["status"])
    return rows, source


def silver_diff(source: dict[str, tuple[str, str]], silver: Iterable) -> dict:
    """Compare silver rows (order_id, amount, status) with the source orders, order by order."""
    left, differing, first = dict(source), 0, ""
    for order_id, amount, status in silver:
        want = left.pop(order_id, None)
        if want is None or Decimal(want[0]) != amount or want[1] != status:
            differing += 1
            was = " ".join(want) if want else "absent"
            first = first or f"{order_id}: source {was}, silver {amount} {status}"
    if left:
        order_id = min(left)
        first = first or f"{order_id}: source {' '.join(left[order_id])}, silver absent"
    return {"source_orders": len(source), "differing": differing + len(left), "first": first}


def main() -> None:
    import boto3
    import duckdb
    import trino
    from botocore.config import Config

    env = os.environ
    catalog, bucket = env["POLARIS_CATALOG"], env["S3_BUCKET_LANDING"]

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
    landing_rows, source = read_landing((get(f["key"]) for f in manifest["files"]), manifest["valid_orders"])

    cur = trino.dbapi.connect(host=env["TRINO_HOST"], port=int(env["TRINO_PORT"]), user="demo").cursor()

    def one(sql: str) -> list:
        cur.execute(sql)
        return text(cur.fetchall())[0]

    def silver_rows():
        cur.execute(f"SELECT order_id, amount, status FROM {catalog}.silver.orders")
        while batch := cur.fetchmany(10_000):
            yield from batch

    bronze_rows = one(f"SELECT count(*) FROM {catalog}.bronze.orders")[0]
    silver = one(
        "SELECT count(*), count(DISTINCT order_id), sum(amount), sum(amount) FILTER (WHERE status <> 'cancelled') "
        f"FROM {catalog}.silver.orders"
    )
    daily = one(f"SELECT sum(order_count), sum(total_amount), sum(revenue) FROM {catalog}.gold.daily_revenue")
    status = one(f"SELECT sum(order_count), sum(total_amount) FROM {catalog}.gold.orders_by_status")

    diff = silver_diff(source, silver_rows())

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

    silver_totals = dict(zip(("rows", "distinct_ids"), map(int, silver[:2]), strict=True))
    silver_totals |= {"amount": silver[2], "revenue": silver[3]}
    print(
        json.dumps(
            {
                "manifest": {k: manifest[k] for k in ("rows_written", "duplicates_injected", "invalid_injected")},
                "landing_rows": landing_rows,
                "bronze_rows": int(bronze_rows),
                "silver_diff": diff,
                "silver": silver_totals,
                "gold": {
                    "daily_revenue": {"orders": int(daily[0]), "amount": daily[1], "revenue": daily[2]},
                    "orders_by_status": {"orders": int(status[0]), "amount": status[1]},
                },
                "parity": parity,
            }
        )
    )


if __name__ == "__main__":
    main()
