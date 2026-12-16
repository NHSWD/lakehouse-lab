"""Metadata ingestion into OpenMetadata and the landing edges of the lineage (issue #147, ADR-0006 s4, s5).

Runs inside the `openmetadata-ingestion` one-shot container (`make metadata-ingest`), not on the host:
  1. Trino   -> tables and columns of bronze, silver and gold (the star schema), read as `svc-e2e` over HTTPS
  2. dbt     -> descriptions, tests, table lineage (source -> silver -> gold) and the `pii` tags (a classification)
  3. Dagster -> the pipelines and their tasks
  4. landing -> the S3 landing files and Kafka topic as containers, with edges into the bronze tables they feed (no tool
               emits these: Spark and dlt do not report lineage, and Spark OpenLineage is out of scope, ADR-0006 s5)
Everything environment-specific comes from the environment. The `metadata` CLI does the ingesting; stdlib otherwise.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TRINO_SERVICE = "lakehouse-trino"
DAGSTER_SERVICE = "lakehouse-dagster"
SUPERSET_SERVICE = "lakehouse-superset"
LANDING_SERVICE = "landing"
SCHEMAS = ("bronze", "silver", "gold")
# What feeds each bronze table, as (container name, description). Mirrors spark/bronze.py, ingestion/shop_dlt.py and the
# clickstream sink; a unit test keeps the target tables equal to the dbt sources.
LANDING = {
    "orders": ("orders", "Immutable order files in the landing bucket (orders/dt=...), loaded by spark/bronze.py"),
    "order_items": ("order_items", "Immutable order item files in the landing bucket, loaded by spark/bronze.py"),
    "customers": ("shop-api-customers", "Customer records from the shop API, loaded by dlt (ingestion/shop_dlt.py)"),
    "products": ("shop-api-products", "Product records from the shop API, loaded by dlt (ingestion/shop_dlt.py)"),
    "clickstream": ("redpanda-clickstream", "Clickstream events on the Redpanda topic, sunk by spark/clickstream.py"),
}


PII_COLUMNS = ("name", "email", "phone", "address")


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def request(method: str, url: str, body: dict | None = None, headers: dict | None = None, timeout: int = 60) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {url}: HTTP {e.code} {e.read()[:300].decode(errors='replace')}") from None
    try:
        return json.loads(raw) if raw else {}
    except ValueError:  # e.g. changePassword answers with an empty or plain-text body
        return {}


def wait_for(url: str, seconds: int = 300) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            request("GET", url, timeout=5)
            return
        except (RuntimeError, OSError):
            if time.monotonic() > deadline:
                raise RuntimeError(f"{url} did not answer within {seconds}s") from None
            time.sleep(3)


# OpenMetadata creates its admin with this password and has no setting to choose another (v2.1 docs). Used once, to
# rotate to the generated OPENMETADATA_ADMIN_PASSWORD; after that the product default no longer works.
INITIAL_ADMIN_PASSWORD = "admin"


def om_login(api: str, email: str, password: str) -> str:
    return request("POST", f"{api}/v1/users/login", {"email": email, "password": b64(password)})["accessToken"]


def om_token(api: str, env=os.environ) -> str:
    """JWT of the OpenMetadata admin, signed in with the generated password (`make env`). On a fresh server the admin
    still has the product's initial password: the first call rotates it to the generated one."""
    email, password = env["OPENMETADATA_ADMIN_EMAIL"], env["OPENMETADATA_ADMIN_PASSWORD"]
    try:
        return om_login(api, email, password)
    except RuntimeError as err:
        if "HTTP 40" not in str(err):  # 400/401: the generated password is not set yet
            raise
    token = om_login(api, email, INITIAL_ADMIN_PASSWORD)
    body = {
        "username": email.split("@", 1)[0],
        "oldPassword": INITIAL_ADMIN_PASSWORD,
        "newPassword": password,
        "confirmPassword": password,
        "requestType": "SELF",
    }
    request("PUT", f"{api}/v1/users/changePassword", body, {"Authorization": f"Bearer {token}"})
    print("openmetadata: admin password rotated to the generated one", flush=True)
    return om_login(api, email, password)


def trino_token(env=os.environ) -> str:
    """Access token of the `svc-e2e` service account (it reads the metadata of every schema)."""
    form = {
        "grant_type": "client_credentials",
        "client_id": "svc-e2e",
        "client_secret": env["KEYCLOAK_SVC_E2E_SECRET"],
    }
    req = urllib.request.Request(env["KEYCLOAK_TOKEN_URL"], data=urllib.parse.urlencode(form).encode())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["access_token"]


def workflow(source: dict, om_api: str, om_jwt: str) -> dict:
    return {
        "source": source,
        "sink": {"type": "metadata-rest", "config": {}},
        "workflowConfig": {
            "loggerLevel": "INFO",
            "openMetadataServerConfig": {
                "hostPort": om_api,
                "authProvider": "openmetadata",
                "securityConfig": {"jwtToken": om_jwt},
            },
        },
    }


def trino_source(env, token: str) -> dict:
    return {
        "type": "trino",
        "serviceName": TRINO_SERVICE,
        "serviceConnection": {
            "config": {
                "type": "Trino",
                "scheme": "trino",
                "hostPort": f"{env['TRINO_HOST']}:{env['TRINO_TLS_PORT']}",
                "username": "service-account-svc-e2e",
                "authType": {"jwt": token},
                "catalog": env["POLARIS_CATALOG"],
                "verify": env["TRINO_CA"],
            }
        },
        "sourceConfig": {
            "config": {
                "type": "DatabaseMetadata",
                "includeTables": True,
                "includeViews": False,
                "markDeletedTables": True,
                "schemaFilterPattern": {"includes": [f"^{s}$" for s in SCHEMAS]},
            }
        },
    }


def dbt_source(manifest: str) -> dict:
    # the path must name a file literally called manifest.json (ADR-0006 s4)
    return {
        "type": "dbt",
        "serviceName": TRINO_SERVICE,
        "sourceConfig": {
            "config": {
                "type": "DBT",
                "dbtConfigSource": {"dbtConfigType": "local", "dbtManifestFilePath": manifest},
                "dbtUpdateDescriptions": True,
                "includeTags": True,
                "dbtClassificationName": "dbtTags",
                "overrideLineage": True,
            }
        },
    }


def dagster_source(env) -> dict:
    return {
        "type": "dagster",
        "serviceName": DAGSTER_SERVICE,
        "serviceConnection": {"config": {"type": "Dagster", "host": env["DAGSTER_URL"], "timeout": 120}},
        "sourceConfig": {"config": {"type": "PipelineMetadata"}},
    }


def superset_source(env) -> dict:
    """Dashboards, charts and datasets of Superset through its API as the local `svc-om` user (provider db works
    under OAuth). `lineageInformation.dbServicePrefixes` makes OpenMetadata link a dataset to the Trino table of the
    same name: Cube names its cubes after the gold tables (ADR-0007 s1), so the edge lands on gold. The config is
    validated against the OpenMetadata models; it is unverified against a live Superset with dashboards (D12)."""
    return {
        "type": "superset",
        "serviceName": SUPERSET_SERVICE,
        "serviceConnection": {
            "config": {
                "type": "Superset",
                "hostPort": env["SUPERSET_URL"],
                "connection": {"provider": "db", "username": "svc-om", "password": env["SUPERSET_OM_PASSWORD"]},
            }
        },
        "sourceConfig": {
            "config": {
                "type": "DashboardMetadata",
                "lineageInformation": {"dbServicePrefixes": [TRINO_SERVICE]},
                "includeDataModels": True,
                "markDeletedDashboards": True,
            }
        },
    }


def superset_up(env) -> bool:
    """Superset is in the optional `bi` profile: ingest it only when it answers."""
    url = env.get("SUPERSET_URL")
    if not url or not env.get("SUPERSET_OM_PASSWORD"):
        return False
    try:
        request("GET", f"{url}/health", timeout=5)
    except (RuntimeError, OSError):
        return False
    return True


def run_workflow(cfg: dict, workdir: Path, name: str) -> None:
    path = workdir / f"{name}.json"
    path.write_text(json.dumps(cfg))
    path.chmod(0o600)  # holds a token
    print(f"== ingest {name}", flush=True)
    subprocess.run(["metadata", "ingest", "-c", str(path)], check=True)


def landing_edges(catalog: str) -> list[tuple[str, str]]:
    """(landing container FQN, bronze table FQN) pairs."""
    return [(f"{LANDING_SERVICE}.{c}", f"{TRINO_SERVICE}.{catalog}.bronze.{t}") for t, (c, _) in LANDING.items()]


def add_landing_lineage(api: str, jwt: str, catalog: str) -> None:
    h = {"Authorization": f"Bearer {jwt}"}
    request(
        "PUT",
        f"{api}/v1/services/storageServices",
        {
            "name": LANDING_SERVICE,
            "serviceType": "CustomStorage",
            "description": "Where the pipeline's data enters the lakehouse: landing bucket, shop API, Redpanda topic",
            "connection": {"config": {"type": "CustomStorage"}},
        },
        h,
    )
    for container, description in LANDING.values():
        request(
            "PUT",
            f"{api}/v1/containers",
            {"name": container, "service": LANDING_SERVICE, "description": description},
            h,
        )
    for src, dst in landing_edges(catalog):
        frm = request("GET", f"{api}/v1/containers/name/{urllib.parse.quote(src, safe='')}", headers=h)
        to = request("GET", f"{api}/v1/tables/name/{urllib.parse.quote(dst, safe='')}", headers=h)
        edge = {
            "fromEntity": {"id": frm["id"], "type": "container"},
            "toEntity": {"id": to["id"], "type": "table"},
            "lineageDetails": {"source": "Manual", "description": "loaded by the Dagster ingestion assets"},
        }
        request("PUT", f"{api}/v1/lineage", {"edge": edge}, h)
        print(f"lineage: {src} -> {dst}", flush=True)


def upstream_names(lineage: dict) -> set[str]:
    return {n.get("fullyQualifiedName", "") for n in lineage.get("nodes", [])}


def check_lineage(upstream: set[str], catalog: str) -> list[str]:
    """What is missing from the upstream of `gold.fct_order_items`: silver, bronze and the landing container."""
    base = f"{TRINO_SERVICE}.{catalog}"
    landing = f"{LANDING_SERVICE}.{LANDING['order_items'][0]}"
    want = [f"{base}.silver.order_items", f"{base}.bronze.order_items", landing]
    return [w for w in want if w not in upstream]


def pii_tagged(columns: list[dict]) -> set[str]:
    """Names of the columns carrying a `pii` classification tag (dbt `tags: [pii]` arrive as `dbtTags.pii`)."""
    return {c["name"] for c in columns if any(t.get("tagFQN", "").endswith(".pii") for t in c.get("tags", []))}


def verify(env=os.environ) -> int:
    """Prove what `main` ingested: the PII tags of silver.customers and the landing-to-gold lineage. Exit 0 = pass."""
    api = env.get("OPENMETADATA_API", "http://openmetadata-server:8585/api")
    catalog = env["POLARIS_CATALOG"]
    h = {"Authorization": f"Bearer {om_token(api, env)}"}
    q = urllib.parse.quote
    base = f"{TRINO_SERVICE}.{catalog}"
    name = q(f"{base}.silver.customers", safe="")
    cust = request("GET", f"{api}/v1/tables/name/{name}?fields=columns,tags", headers=h)
    tagged = pii_tagged(cust.get("columns", []))
    if tagged != set(PII_COLUMNS):
        print(f"FAIL: pii tags on silver.customers are {sorted(tagged)}, want {sorted(PII_COLUMNS)}", file=sys.stderr)
        return 1
    print(f"ok: pii classification on silver.customers: {sorted(tagged)}")
    fct = f"{base}.gold.fct_order_items"
    lin = request("GET", f"{api}/v1/lineage/table/name/{q(fct, safe='')}?upstreamDepth=3&downstreamDepth=0", headers=h)
    missing = check_lineage(upstream_names(lin), catalog)
    if missing:
        print(f"FAIL: no lineage into gold.fct_order_items from {missing}", file=sys.stderr)
        return 1
    print("ok: lineage landing -> bronze -> silver -> gold.fct_order_items")
    return verify_superset(api, h, base)


def verify_superset(api: str, h: dict, base: str) -> int:
    """When Superset was ingested and has dashboards, each chart's dataset must trace back to a gold table."""
    q = urllib.parse.quote
    try:
        dash = request("GET", f"{api}/v1/dashboards?service={SUPERSET_SERVICE}&limit=50", headers=h).get("data", [])
    except RuntimeError:
        dash = []
    if not dash:
        print("skip: no Superset dashboards ingested yet")
        return 0
    for d in dash:
        lin = request(
            "GET", f"{api}/v1/lineage/dashboard/name/{q(d['fullyQualifiedName'], safe='')}?upstreamDepth=3", headers=h
        )
        if not any(n.get("fullyQualifiedName", "").startswith(f"{base}.gold.") for n in lin.get("nodes", [])):
            print(f"FAIL: dashboard {d['fullyQualifiedName']} has no lineage to a gold table", file=sys.stderr)
            return 1
    print(f"ok: {len(dash)} Superset dashboard(s) trace to gold")
    return 0


def main(env=os.environ) -> int:
    api = env.get("OPENMETADATA_API", "http://openmetadata-server:8585/api")
    manifest = env.get("DBT_MANIFEST", "/data/manifest.json")
    if not Path(manifest).is_file():
        print(f"no {manifest}: run `make metadata-ingest`, which copies it from the Dagster container", file=sys.stderr)
        return 2
    wait_for(f"{api}/v1/system/version")
    jwt = om_token(api, env)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        run_workflow(workflow(trino_source(env, trino_token(env)), api, jwt), work, "trino")
        run_workflow(workflow(dbt_source(manifest), api, jwt), work, "dbt")
        run_workflow(workflow(dagster_source(env), api, jwt), work, "dagster")
        if superset_up(env):
            run_workflow(workflow(superset_source(env), api, jwt), work, "superset")
        else:
            print("superset: not running (profile bi), dashboards not ingested", flush=True)
    add_landing_lineage(api, jwt, env["POLARIS_CATALOG"])
    print("metadata ingestion done")
    return 0


if __name__ == "__main__":
    sys.exit(verify() if sys.argv[1:] == ["--verify"] else main())
