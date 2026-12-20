"""Static checks of the Dagster code location (issue #39). Dagster itself is only in the image, so
`scripts/smoke_etl.sh`
verifies the graph live."""

import re
from pathlib import Path

from ingestion import landing
from spark import bronze, clickstream

ROOT = Path(__file__).resolve().parents[2]
DAGSTER = ROOT / "deploy" / "images" / "dagster"
DAGSTER_CONFIG = ROOT / "deploy" / "config" / "dagster"
COMPOSE = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()


def test_the_container_gets_every_variable_the_assets_read():
    service = COMPOSE.split("\n  dagster-daemon:\n", 1)[1].split("\n  dagster-webserver:\n", 1)[0]
    for name in {*landing.S3_ENV, *bronze.REQUIRED_ENV, *clickstream.REQUIRED_ENV}:
        assert f"      {name}: " in service, name


def test_the_image_copies_every_part_of_the_code_location():
    dockerfile = (DAGSTER / "Dockerfile").read_text()
    for package in ("ingestion", "orchestration", "spark", "transform"):
        assert re.search(rf"^COPY --chown=dagster:dagster {package} ", dockerfile, re.M), package


# the whole context, in order: a later rule wins, so the deny rules must stay after the allow rules
BUILD_CONTEXT_RULES = [
    "**",
    "!deploy/images/dagster/requirements.txt",
    "!deploy/images/dagster/entrypoint-code.sh",
    "!ingestion/*.py",
    "!orchestration/*.py",
    "!spark/*.py",
    "!transform/dbt_project.yml",
    "!transform/profiles.yml",
    *(f"!transform/{part}/**/*.{ext}" for part in ("macros", "models") for ext in ("sql", "yml")),
    "!transform/snapshots/**/*.yml",
    *(f"!transform/tests/**/*.{ext}" for ext in ("sql", "yml")),
    "**/*.py/**",
    "**/*.sql/**",
    "**/*.yml/**",
    "**/.*",
    "**/*[Ss][Ee][Cc][Rr][Ee][Tt]*",
]


def test_the_build_context_admits_only_the_expected_files():
    lines = (DAGSTER / "Dockerfile.dockerignore").read_text().splitlines()
    assert [r for r in lines if r and not r.startswith("#")] == BUILD_CONTEXT_RULES


def test_the_daemon_waits_for_the_shop_api_and_knows_where_it_is():
    service = COMPOSE.split("\n  dagster-daemon:\n", 1)[1].split("\n  dagster-webserver:\n", 1)[0]
    assert "      SHOP_API_URL: ${SHOP_API_URL:?" in service
    assert "      RUNTIME__DLTHUB_TELEMETRY: ${RUNTIME__DLTHUB_TELEMETRY:?" in service
    assert re.search(r"      shop-api:\n        condition: service_healthy", service)


def test_the_image_locks_dlt_and_the_dagster_integration():
    lock = (DAGSTER / "requirements.in").read_text()
    assert "dlt[filesystem,parquet]==1.33.0" in lock and "dagster-dlt==0.29.33" in lock
    hashes = (DAGSTER / "requirements.txt").read_text()
    for pin in ("dlt==1.33.0", "dagster-dlt==0.29.33", "s3fs=="):
        assert pin in hashes, pin


def test_the_asset_graph_has_the_dlt_assets_ahead_of_bronze():
    src = (ROOT / "orchestration" / "definitions.py").read_text()
    for want in (
        'dg.AssetKey("dlt_shop_customers")',
        'dg.AssetKey("dlt_shop_products")',
        "def bronze_customers",
        "def bronze_products",
    ):
        assert want in src, want


def test_the_sink_asset_uses_the_shared_iceberg_pool():
    text = (ROOT / "orchestration" / "definitions.py").read_text()
    assert 'ICEBERG_WRITES_POOL = "iceberg_writes"' in text
    assert "pool=ICEBERG_WRITES_POOL" in text


def test_maintenance_shares_the_pool_and_stays_out_of_the_pipelines():
    text = (ROOT / "orchestration" / "definitions.py").read_text()
    assert text.count("pool=ICEBERG_WRITES_POOL") == 2
    assert "def iceberg_maintenance" in text
    assert "PIPELINE_SELECTION = dg.AssetSelection.all() - MAINTENANCE_SELECTION" in text
    assert "FreshnessPolicy.time_window" in text and "weekly_maintenance" in text
    assert "default_limit: 1" in (DAGSTER_CONFIG / "dagster.yaml").read_text()
