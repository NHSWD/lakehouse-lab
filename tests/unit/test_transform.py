"""Static checks of the dbt project (issue #38). No dbt or Trino needed; the models are verified live."""

import re
from pathlib import Path

from ingestion import orders

ROOT = Path(__file__).resolve().parents[2]
TRANSFORM = ROOT / "transform"
SOURCES = [p for p in TRANSFORM.rglob("*") if p.suffix in {".sql", ".yml"} and "target" not in p.parts]


def test_statuses_match_the_generator():
    text = (TRANSFORM / "dbt_project.yml").read_text()
    statuses = re.search(r"^  order_statuses: \[(.+)\]$", text, re.M).group(1)
    assert tuple(s.strip() for s in statuses.split(",")) == orders.STATUSES


def test_no_endpoint_or_catalog_name_is_hard_coded():
    for path in SOURCES:
        text = path.read_text()
        assert not re.search(r"https?://|seaweedfs|polaris:|trino:\d", text), path
        assert not re.search(r"(database|catalog):\s*[\"']?lakehouse\b|\blakehouse\.(bronze|silver|gold)\b", text), path


def test_compose_passes_every_variable_dbt_reads_to_the_container_that_runs_it():
    used = {name for path in SOURCES for name in re.findall(r"env_var\('([A-Z0-9_]+)'\)", path.read_text())}
    assert used == {"TRINO_HOST", "TRINO_PORT", "TRINO_CA", "POLARIS_CATALOG"}
    compose = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()
    service = compose.split("\n  dagster-daemon:\n", 1)[1].split("\n  dagster-webserver:\n", 1)[0]
    for name in used:
        assert f"      {name}: " in service, name


def test_the_minimum_tables_of_adr_0003_exist():
    models = {f"{p.parent.name}.{p.stem}" for p in (TRANSFORM / "models").rglob("*.sql")}
    assert {"silver.orders", "gold.daily_revenue", "gold.orders_by_status"} <= models


def test_the_star_schema_exists():
    models = {f"{p.parent.name}.{p.stem}" for p in (TRANSFORM / "models").rglob("*.sql")}
    assert {f"silver.{n}" for n in ("order_items", "customers", "products", "clickstream")} <= models
    assert {f"gold.{n}" for n in ("dim_product", "dim_date", "fct_order_items", "fct_page_views")} <= models
    assert "name: dim_customer" in (TRANSFORM / "snapshots" / "dim_customer.yml").read_text()


def test_the_image_build_context_includes_the_snapshots():
    ignore = (ROOT / "deploy" / "compose" / "dagster" / "Dockerfile.dockerignore").read_text()
    assert "!transform/snapshots/**/*.yml" in ignore


def test_sample_notebooks_are_valid_and_carry_no_outputs_or_secrets():
    import json

    notebooks = sorted((ROOT / "deploy" / "compose" / "jupyter" / "notebooks").glob("*.ipynb"))
    assert [p.name for p in notebooks] == ["01_duckdb.ipynb", "02_trino.ipynb", "03_spark_connect.ipynb"]
    for path in notebooks:
        cells = json.loads(path.read_text())["cells"]
        assert all(not c.get("outputs") for c in cells if c["cell_type"] == "code"), path
        assert not re.search(r"https?://|seaweedfs|polaris:|trino:\d", path.read_text()), path
