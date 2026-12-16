"""Static checks of the metadata ingestion (issue #147, ADR-0006 s4, s5). No Docker and no OpenMetadata needed."""

import json
import re
from pathlib import Path

from governance import ingest, rules

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()
ENV = {
    "TRINO_HOST": "trino",
    "TRINO_TLS_PORT": "8443",
    "POLARIS_CATALOG": "polaris",
    "TRINO_CA": "/etc/trino-tls/trino.pem",
    "DAGSTER_URL": "http://dagster-webserver:3000",
}


def tagged_columns(path: Path, model: str) -> list[str]:
    """Columns of `model` with `tags: [pii]` (the same indent-based reading as rules.pii_columns)."""
    cols: list[str] = []
    in_model, column = False, None
    for line in path.read_text().splitlines():
        if m := re.match(r"^  - name: (\S+)\s*$", line):
            in_model, column = m.group(1) == model, None
        elif m := re.match(r"^      - name: (\S+)\s*$", line):
            column = m.group(1)
        elif in_model and column and re.match(r"^        tags: \[pii\]\s*$", line):
            cols.append(column)
    return cols


def test_every_pii_meta_has_the_pii_tag():
    """ADR-0006 s3: OpenMetadata ignores `meta`, so the masks (meta) and the classification (tags) share one list."""
    for table, path in rules.PII_SOURCES.items():
        assert tagged_columns(path, table.split(".", 1)[1]) == rules.pii_columns(path, table.split(".", 1)[1]), table
    assert set(ingest.PII_COLUMNS) == {c for cols in rules.pii_tables().values() for c in cols}


def test_landing_covers_exactly_the_dbt_sources():
    sources = (ROOT / "transform" / "models" / "sources.yml").read_text()
    tables = set(re.findall(r"^      - name: (\w+)$", sources, re.M))
    assert set(ingest.LANDING) == tables
    containers = [c for c, _ in ingest.LANDING.values()]
    assert len(set(containers)) == len(containers)


def test_landing_edges_end_in_bronze_tables_of_the_trino_service():
    edges = ingest.landing_edges("polaris")
    assert all(dst.startswith("lakehouse-trino.polaris.bronze.") for _, dst in edges)
    assert all(src.startswith("landing.") for src, _ in edges)


def test_trino_workflow_logs_in_as_the_service_account_and_reads_only_the_star_schema():
    cfg = ingest.workflow(ingest.trino_source(ENV, "TOKEN"), "http://om/api", "OMJWT")
    conn = cfg["source"]["serviceConnection"]["config"]
    assert conn["authType"] == {"jwt": "TOKEN"}
    assert conn["username"] == "service-account-svc-e2e"
    assert conn["hostPort"] == "trino:8443"
    assert conn["verify"] == "/etc/trino-tls/trino.pem"  # verified, never disabled
    schemas = cfg["source"]["sourceConfig"]["config"]["schemaFilterPattern"]["includes"]
    assert schemas == ["^bronze$", "^silver$", "^gold$"]
    assert cfg["workflowConfig"]["openMetadataServerConfig"]["securityConfig"] == {"jwtToken": "OMJWT"}
    json.dumps(cfg)


def test_dbt_workflow_reads_a_file_named_manifest_json_and_ingests_tags_into_the_trino_service():
    src = ingest.dbt_source("/data/manifest.json")
    assert Path(src["sourceConfig"]["config"]["dbtConfigSource"]["dbtManifestFilePath"]).name == "manifest.json"
    assert src["serviceName"] == ingest.trino_source(ENV, "t")["serviceName"]  # tables and dbt meet in one service
    assert src["sourceConfig"]["config"]["includeTags"] is True


def test_dagster_workflow_targets_the_internal_webserver():
    assert ingest.dagster_source(ENV)["serviceConnection"]["config"]["host"] == "http://dagster-webserver:3000"


def test_verify_helpers():
    cols = [{"name": "email", "tags": [{"tagFQN": "dbtTags.pii"}]}, {"name": "customer_id", "tags": []}, {"name": "x"}]
    assert ingest.pii_tagged(cols) == {"email"}
    full = {"lakehouse-trino.polaris.silver.order_items", "lakehouse-trino.polaris.bronze.order_items"}
    full |= {"landing.order_items"}
    assert ingest.check_lineage(full, "polaris") == []
    assert ingest.check_lineage(full - {"landing.order_items"}, "polaris") == ["landing.order_items"]


def test_ingestion_service_is_a_governance_one_shot_that_make_up_never_starts():
    block = COMPOSE[COMPOSE.index("  openmetadata-ingestion:") :]
    block = block[: block.index("\nvolumes:")]
    assert "profiles: [governance]" in block
    assert re.search(r"^    scale: 0$", block, re.M)
    assert "mem_limit: 1g" in block
    assert "KEYCLOAK_SVC_E2E_SECRET" in block and "KEYCLOAK_SVC_DBT_SECRET" not in block
    assert ":ro" in block  # governance code, manifest and certificate are read-only mounts


def test_the_image_pins_the_server_version_with_hashes():
    base = ROOT / "deploy" / "compose" / "openmetadata-ingestion"
    assert "openmetadata-ingestion[trino,dbt,dagster]==2.1.1.0" in (base / "requirements.in").read_text()
    assert "openmetadata/server:2.1.1@" in COMPOSE
    assert "--require-hashes" in (base / "Dockerfile").read_text()
    assert "--hash=sha256:" in (base / "requirements.txt").read_text()
