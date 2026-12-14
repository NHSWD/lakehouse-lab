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
    assert used == {"TRINO_HOST", "TRINO_PORT", "POLARIS_CATALOG"}
    compose = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()
    service = compose.split("\n  dagster-daemon:\n", 1)[1].split("\n  dagster-webserver:\n", 1)[0]
    for name in used:
        assert f"      {name}: " in service, name


def test_the_minimum_tables_of_adr_0003_exist():
    models = {f"{p.parent.name}.{p.stem}" for p in (TRANSFORM / "models").rglob("*.sql")}
    assert {"silver.orders", "gold.daily_revenue", "gold.orders_by_status"} <= models
