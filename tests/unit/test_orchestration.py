"""Static checks of the Dagster code location (issue #39). Dagster itself is only in the image, so `make smoke-etl`
verifies the graph live."""

import re
from pathlib import Path

from ingestion import landing
from spark import bronze_orders

ROOT = Path(__file__).resolve().parents[2]
DAGSTER = ROOT / "deploy" / "compose" / "dagster"
COMPOSE = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()


def test_the_container_gets_every_variable_the_assets_read():
    service = COMPOSE.split("\n  dagster-daemon:\n", 1)[1].split("\n  dagster-webserver:\n", 1)[0]
    for name in {*landing.S3_ENV, *bronze_orders.REQUIRED_ENV}:
        assert f"      {name}: " in service, name


def test_the_image_copies_every_part_of_the_code_location():
    dockerfile = (DAGSTER / "Dockerfile").read_text()
    for package in ("ingestion", "orchestration", "spark", "transform"):
        assert re.search(rf"^COPY --chown=dagster:dagster {package} ", dockerfile, re.M), package


# the whole context, in order: a later rule wins, so the deny rules must stay after the allow rules
BUILD_CONTEXT_RULES = [
    "**",
    "!deploy/compose/dagster/requirements.txt",
    "!deploy/compose/dagster/entrypoint-code.sh",
    "!ingestion/*.py",
    "!orchestration/*.py",
    "!spark/*.py",
    "!transform/dbt_project.yml",
    "!transform/profiles.yml",
    *(f"!transform/{part}/**/*.{ext}" for part in ("macros", "models", "tests") for ext in ("sql", "yml")),
    "**/*.py/**",
    "**/*.sql/**",
    "**/*.yml/**",
    "**/.*",
    "**/*[Ss][Ee][Cc][Rr][Ee][Tt]*",
]


def test_the_build_context_admits_only_the_expected_files():
    lines = (DAGSTER / "Dockerfile.dockerignore").read_text().splitlines()
    assert [r for r in lines if r and not r.startswith("#")] == BUILD_CONTEXT_RULES
