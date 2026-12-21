"""Measurements for `make demo-m2`, run inside the code-location container (`python - <mode> ...` through
`kubectl exec`).

Collects counts, differences and query results only and prints them as one JSON line; tests/e2e/demo_m2.py judges them.
Every endpoint, name and credential comes from the container environment. Module level is stdlib only, so the unit
tests can import the helpers on the host.

Modes: `measure <day> <events> <deliveries>`  reconciliation of every source, the star schema and the engine parity;
       `clickstream-rows`                     rows in bronze.clickstream now, 0 before the table exists;
       `tables`                               files, snapshots and rows per lakehouse table, and the star query results;
       `drop-manifest-file`                   drops a file from the orders manifest, runs the bronze load, restores it.
"""

import csv
import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from decimal import Decimal
from urllib.parse import urlsplit

# the gold queries: the same text runs in Trino and in DuckDB, only the catalog prefix differs
STAR_QUERY = """
SELECT d.year, d.month, p.category,
       count(DISTINCT f.order_id) AS orders,
       sum(f.quantity) AS units,
       sum(f.line_amount) AS revenue,
       count(DISTINCT f.customer_key) AS customer_versions
FROM {c}gold.fct_order_items AS f
JOIN {c}gold.dim_date AS d ON f.date_key = d.date_key
JOIN {c}gold.dim_product AS p ON f.product_key = p.product_key
WHERE f.status <> 'cancelled'
GROUP BY d.year, d.month, p.category
ORDER BY d.year, d.month, p.category
"""
QUERIES = {
    "daily_revenue": "SELECT order_date, order_count, total_amount, revenue FROM {c}gold.daily_revenue ORDER BY 1",
    "orders_by_status": "SELECT status, order_count, total_amount FROM {c}gold.orders_by_status ORDER BY 1",
    "star": STAR_QUERY,
}
NAMESPACES = ("bronze", "silver", "gold")
EMAIL = re.compile(r"^[^@ ]+@[^@ ]+\.[^@ ]+$")  # transform/models/silver/customers.sql
MISSING_FROM_MANIFEST = "missing from the landing manifest"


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


def count_rows(bodies: Iterable[str]) -> int:
    """Rows in the landed CSV files (header lines excluded)."""
    return sum(1 for body in bodies for _ in csv.DictReader(io.StringIO(body)))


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


def expected_customers(records: Iterable[dict]) -> dict[str, tuple]:
    """The valid customers of the shop generator as silver keeps them: customer_id -> (name, email, phone, address)."""
    return {
        r["customer_id"]: (r["name"], r["email"], r["phone"], r["address"])
        for r in records
        if r["name"] is not None and r["email"] is not None and EMAIL.match(r["email"])
    }


def expected_products(records: Iterable[dict]) -> dict[str, tuple]:
    """The valid products as silver keeps them: product_id -> (name, category, price)."""
    return {
        r["product_id"]: (r["name"], r["category"], Decimal(f"{r['price']:.2f}"))
        for r in records
        if r["name"] is not None and r["price"] > 0
    }


def rows_diff(expected: dict[str, tuple], actual: Iterable) -> dict:
    """Compare silver rows (key, *values) with the expected latest versions, key by key."""
    left, differing, first, seen = dict(expected), 0, "", 0
    for key, *values in actual:
        seen += 1
        want = left.pop(key, None)
        if want is None or tuple(values) != want:
            differing += 1
            first = first or f"{key}: expected {want}, silver {tuple(values)}"
    if left:
        key = min(left)
        first = first or f"{key}: expected {left[key]}, silver absent"
    return {"expected": len(expected), "rows": seen, "differing": differing + len(left), "first": first}


def drop_last_file(manifest: dict) -> dict:
    """The manifest without its last file, still consistent (rows_written), so only the bronze check can object."""
    files = manifest["files"][:-1]
    return manifest | {"files": files, "rows_written": sum(f["rows"] for f in files)}


def s3_client(env):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=env["S3_ENDPOINT"],
        region_name=env["S3_REGION"],
        aws_access_key_id=env["S3_ACCESS_KEY"],
        aws_secret_access_key=env["S3_SECRET_KEY"],
        config=Config(s3={"addressing_style": "path"}),
    )


def trino_cursor(env):
    sys.path.insert(0, "/opt/dagster/code")  # this script is piped into the code-location container
    from orchestration import trino_auth

    return trino_auth.connect("svc-dagster", "demo", env).cursor()


def duckdb_connection(env):
    import duckdb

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
        f"ATTACH {literal(env['POLARIS_CATALOG'])} AS lh (TYPE iceberg, SECRET polaris, "
        f"ENDPOINT {literal(env['POLARIS_URL'] + '/api/catalog')}, ACCESS_DELEGATION_MODE 'none')"
    )
    return db


def fetch(cur, sql: str):
    """Rows of a query, in batches."""
    cur.execute(sql)
    while batch := cur.fetchmany(10_000):
        yield from batch


def measure(env, day: int, events: int, deliveries: int) -> dict:
    from ingestion import shop, shop_dlt

    catalog, bucket = env["POLARIS_CATALOG"], env["S3_BUCKET_LANDING"]
    s3 = s3_client(env)

    def get(key: str) -> bytes:
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read()

    def manifest(entity: str) -> dict:
        return json.loads(get(f"_manifests/{entity}/manifest.json"))

    cur = trino_cursor(env)

    def one(sql: str) -> list:
        cur.execute(sql)
        return text(cur.fetchall())[0]

    def count(table: str) -> int:
        return int(one(f"SELECT count(*) FROM {catalog}.{table}")[0])

    sources = {}
    for entity in ("orders", "order_items"):
        man = manifest(entity)
        bodies = (get(f["key"]).decode() for f in man["files"])
        rows, source = read_landing(bodies, man["valid_rows"]) if entity == "orders" else (count_rows(bodies), {})
        sources[entity] = {
            "manifest": {k: man[k] for k in ("rows_written", "duplicates_injected", "invalid_injected")},
            "landing_rows": rows,
            "bronze_rows": count(f"bronze.{entity}"),
            "silver_rows": count(f"silver.{entity}"),
            "silver_distinct": int(one(f"SELECT count(DISTINCT {entity[:-1]}_id) FROM {catalog}.silver.{entity}")[0]),
            "valid_rows": man["valid_rows"],
        }
        if entity == "orders":
            sources[entity]["diff"] = silver_diff(
                source, fetch(cur, f"SELECT order_id, amount, status FROM {catalog}.silver.orders")
            )

    cfg = shop.ShopConfig()
    for entity, key, columns, expected in (
        ("customers", "customer_id", "name, email, phone, address", expected_customers(shop.customers(cfg, day))),
        ("products", "product_id", "name, category, price", expected_products(shop.products(cfg, day))),
    ):
        man = manifest(entity)
        sources[entity] = {
            "manifest": {k: man[k] for k in ("rows_written", "duplicates_injected", "invalid_injected")},
            "landing_rows": sum(shop_dlt.parquet_rows(get(f["key"])) for f in man["files"]),
            "bronze_rows": count(f"bronze.{entity}"),
            "silver_rows": count(f"silver.{entity}"),
            "diff": rows_diff(
                expected, fetch(cur, f"SELECT {key}, {columns} FROM {catalog}.silver.{entity} ORDER BY {key}")
            ),
        }

    bronze = one(
        f"SELECT count(*), count(DISTINCT json_extract_scalar(value, '$.event_id')) FROM {catalog}.bronze.clickstream"
    )
    silver = one(
        f"SELECT count(*), count(DISTINCT event_id), min(event_id), max(event_id) FROM {catalog}.silver.clickstream"
    )
    clickstream = {
        "events": events,
        "deliveries": deliveries,
        "bronze_rows": int(bronze[0]),
        "bronze_distinct": int(bronze[1]),
        "silver_rows": int(silver[0]),
        "silver_distinct": int(silver[1]),
        "first": silver[2],
        "last": silver[3],
    }

    versions = one(
        "SELECT count(*), count(DISTINCT customer_id), "
        f"count(*) FILTER (WHERE dbt_valid_to IS NULL) FROM {catalog}.gold.dim_customer"
    )
    multi = one(
        f"SELECT count(*) FROM (SELECT customer_id FROM {catalog}.gold.dim_customer GROUP BY 1 HAVING count(*) > 1)"
    )
    dim_customer = {
        "versions": int(versions[0]),
        "customers": int(versions[1]),
        "current": int(versions[2]),
        "with_history": int(multi[0]),
        "silver_customers": sources["customers"]["silver_rows"],
    }

    db = duckdb_connection(env)
    parity = {}
    for name, query in QUERIES.items():
        parity[name] = {
            "trino": text(fetch(cur, query.format(c=f"{catalog}."))),
            "duckdb": text(db.execute(query.format(c="lh.")).fetchall()),
        }
    return {
        "sources": sources,
        "clickstream": clickstream,
        "dim_customer": dim_customer,
        "parity": parity,
        "gold_rows": {t: count(f"gold.{t}") for t in ("dim_product", "dim_date", "fct_order_items", "fct_page_views")},
    }


def clickstream_rows(env) -> dict:
    """Rows an earlier run on this cluster left in bronze: the demo counts only the deliveries it adds."""
    catalog = env["POLARIS_CATALOG"]
    cur = trino_cursor(env)
    cur.execute(f"SHOW SCHEMAS FROM {catalog} LIKE 'bronze'")
    if cur.fetchall():
        cur.execute(f"SHOW TABLES FROM {catalog}.bronze LIKE 'clickstream'")
        if cur.fetchall():
            cur.execute(f"SELECT count(*) FROM {catalog}.bronze.clickstream")
            return {"bronze_rows": int(cur.fetchall()[0][0])}
    return {"bronze_rows": 0}


def tables(env) -> dict:
    """Files, snapshots and rows per table, and the star query results, to compare before and after maintenance."""
    catalog = env["POLARIS_CATALOG"]
    cur = trino_cursor(env)
    result = {}
    for ns in NAMESPACES:
        cur.execute(f"SHOW TABLES FROM {catalog}.{ns}")
        for (name,) in cur.fetchall():
            ref = f'{catalog}.{ns}."{name}'
            counts = []
            for suffix in ('"', '$files"', '$snapshots"'):
                cur.execute(f"SELECT count(*) FROM {ref}{suffix}")
                counts.append(int(cur.fetchone()[0]))
            result[f"{ns}.{name}"] = dict(zip(("rows", "files", "snapshots"), counts, strict=True))
    return {
        "tables": result,
        "queries": {n: text(fetch(cur, q.format(c=f"{catalog}."))) for n, q in QUERIES.items()},
    }


def drop_manifest_file(env) -> dict:
    """#89: the bronze load has to fail when bronze holds a file the manifest no longer lists. Always restores."""
    bucket = env["S3_BUCKET_LANDING"]
    key = "_manifests/orders/manifest.json"
    s3 = s3_client(env)
    original = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    manifest = json.loads(original)
    dropped = manifest["files"][-1]["key"]
    s3.put_object(Bucket=bucket, Key=key, Body=(json.dumps(drop_last_file(manifest), indent=2) + "\n").encode())
    try:
        p = subprocess.run(
            [sys.executable, "-m", "spark.bronze", "orders"],
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
            cwd="/opt/dagster/code",
        )
    finally:
        s3.put_object(Bucket=bucket, Key=key, Body=original)
    restored = s3.get_object(Bucket=bucket, Key=key)["Body"].read() == original
    message = (p.stderr.strip().splitlines() or [""])[-1]
    loud = MISSING_FROM_MANIFEST in p.stderr + p.stdout
    return {"dropped": dropped, "exit": p.returncode, "loud": loud, "message": message[-400:], "restored": restored}


def main(argv: list[str]) -> None:
    mode = argv[0] if argv else "measure"
    if mode == "measure":
        day, events, deliveries = (int(a) for a in argv[1:4])
        out = measure(os.environ, day, events, deliveries)
    elif mode == "clickstream-rows":
        out = clickstream_rows(os.environ)
    elif mode == "tables":
        out = tables(os.environ)
    elif mode == "drop-manifest-file":
        out = drop_manifest_file(os.environ)
    else:
        raise SystemExit(f"unknown mode {mode!r}")
    print(json.dumps(out))


if __name__ == "__main__":
    main(sys.argv[1:])
