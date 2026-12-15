"""Pure logic of the landing -> bronze job (issue #37). No Spark or Docker needed; the Spark path is verified live."""

import json
from pathlib import Path

import pytest

from ingestion import landing, orders, shop
from spark import bronze as job

ROOT = Path(__file__).resolve().parents[2]
ENV = dict.fromkeys(job.REQUIRED_ENV, "x")


def test_landing_contract_matches_the_generator():
    assert set(job.SOURCES) == {*orders.ENTITY_COLUMNS, "customers", "products"}
    for name, source in job.SOURCES.items():
        assert source.manifest_key == landing.manifest_key(name)
    for name in orders.ENTITY_COLUMNS:
        assert job.SOURCES[name].columns == orders.ENTITY_COLUMNS[name]
        assert job.SOURCES[name].fmt == "csv"


def test_shop_sources_are_the_parquet_columns_the_api_serves():
    cfg = shop.ShopConfig()
    for name, records in (("customers", shop.customers(cfg)), ("products", shop.products(cfg))):
        assert job.SOURCES[name].fmt == "parquet"
        assert job.SOURCES[name].columns == tuple(records[0])  # dlt's _dlt_* columns are not part of the contract


def test_bronze_file_missing_from_the_manifest_fails_loudly():
    expected = {"s3a://b/orders/a.csv": 1}
    job.check_manifest_covers({"s3a://b/orders/a.csv"}, expected)
    with pytest.raises(ValueError, match="missing from the landing manifest, first s3a://b/orders/z.csv"):
        job.check_manifest_covers({"s3a://b/orders/a.csv", "s3a://b/orders/z.csv"}, expected)


def test_unknown_source_is_rejected():
    with pytest.raises(SystemExit, match="unknown source"):
        job.run(ENV, "nope")


def test_expected_rows_from_a_real_manifest_adds_up(tmp_path):
    man = orders.write_orders(orders.Config(orders=300, days=3), landing.LocalSink(tmp_path))["orders"]
    manifest = json.loads((tmp_path / job.SOURCES["orders"].manifest_key).read_text())
    expected = job.expected_rows(manifest, "some-bucket")
    assert set(expected) == {f"s3a://some-bucket/{f['key']}" for f in man["files"]}
    assert sum(expected.values()) == man["rows_written"]


@pytest.mark.parametrize(
    "manifest",
    [
        {"files": [], "rows_written": 0},
        {"files": [{"key": "orders/a.csv", "rows": 1}], "rows_written": 2},
        {"files": [{"key": "orders/a.csv", "rows": 1}] * 2, "rows_written": 2},
    ],
)
def test_empty_or_inconsistent_manifest_is_rejected(manifest):
    with pytest.raises(ValueError):
        job.expected_rows(manifest, "b")


def test_check_counts_reports_missing_extra_and_short_files():
    job.check_counts({"a": 1}, {"a": 1}, "s")
    for actual in ({}, {"a": 2}, {"a": 1, "b": 1}):
        with pytest.raises(ValueError, match="1 file"):
            job.check_counts({"a": 1}, actual, "s")


@pytest.mark.parametrize("name", job.REQUIRED_ENV)
def test_every_setting_is_required_and_named_in_the_error(name):
    with pytest.raises(SystemExit, match=name):
        job.settings({**ENV, name: ""})
    assert job.settings(ENV) == ENV


def test_compose_passes_every_setting_to_the_container_that_runs_the_job():
    compose = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()
    service = compose.split("\n  dagster-daemon:\n", 1)[1].split("\n  dagster-webserver:\n", 1)[0]
    for name in job.REQUIRED_ENV:
        assert f"      {name}: " in service, name
