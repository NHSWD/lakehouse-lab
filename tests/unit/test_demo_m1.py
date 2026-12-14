"""The judging logic of `make demo-m1` (tests/e2e/demo_m1.py); no Docker."""

import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import budget
from tests.e2e import demo_m1

ROOT = Path(__file__).resolve().parents[2]


def measured(**over):
    rows = [["paid", "2", "3.00"]]
    base = {
        "manifest": {"rows_written": 13, "duplicates_injected": 2, "invalid_injected": 1},
        "landing_rows": 13,
        "bronze_rows": 13,
        "silver": {"rows": 10, "distinct_ids": 10, "amount": "30.00", "revenue": "25.00"},
        "gold": {
            "daily_revenue": {"orders": 10, "amount": "30.00", "revenue": "25.00"},
            "orders_by_status": {"orders": 10, "amount": "30.00"},
        },
        "parity": {"orders_by_status": {"trino": rows, "duckdb": [list(r) for r in rows]}},
    }
    return base | over


def failed(checks):
    return [name for name, ok, _ in checks if not ok]


def test_reconcile_passes_on_a_clean_load():
    assert failed(demo_m1.reconcile(measured(), 10)) == []


def test_reconcile_catches_silver_dropping_valid_rows():
    silver = {"rows": 9, "distinct_ids": 9, "amount": "27.00", "revenue": "22.00"}
    assert "silver = rows_written - duplicates - invalid" in failed(demo_m1.reconcile(measured(silver=silver), 10))


def test_reconcile_catches_stale_bronze_rows():
    assert failed(demo_m1.reconcile(measured(bronze_rows=99), 10)) == ["bronze = landing"]


@pytest.mark.parametrize("duckdb", [[["paid", "2", "3.01"]], []])
def test_reconcile_catches_engine_differences(duckdb):
    parity = {"orders_by_status": {"trino": [["paid", "2", "3.00"]], "duckdb": duckdb}}
    assert failed(demo_m1.reconcile(measured(parity=parity), 10)) == ["Trino = DuckDB: gold.orders_by_status"]


def nodes(run_id="r1", status="SUCCEEDED"):
    check = {"name": "unique", "executionForLatestMaterialization": {"runId": run_id, "status": status}}
    return [
        {
            "assetKey": {"path": key.split("/")},
            "dependencyKeys": [{"path": d.split("/")} for d in deps],
            "assetMaterializations": [{"runId": run_id}],
            "assetChecksOrError": {"checks": [check] if key == "silver/orders" else []},
        }
        for key, deps in demo_m1.GRAPH.items()
    ]


def test_dagster_checks():
    assert failed(demo_m1.dagster_checks(nodes(), "r1")) == []
    assert len(failed(demo_m1.dagster_checks(nodes(run_id="older"), "r1"))) == 2
    assert failed(demo_m1.dagster_checks(nodes(status="FAILED"), "r1")) == ["dbt tests (asset checks) passed"]


def test_parse_size():
    assert demo_m1.parse_size("1.5GiB") == 3 * 2**29
    assert demo_m1.parse_size("812KiB") == 812 * 2**10
    assert demo_m1.parse_size("0B") == 0


@pytest.mark.parametrize(("gib", "verdict"), [(6.8, "| within |"), (7.0, "OVER by more than 15%")])
def test_memory_report_flags_more_than_15_percent_over(gib, verdict):
    table = budget.load_table()  # core budget: 6 GiB
    rendered = budget.Report(["core"], {"trino": ("core", 8 * budget.GIB, 1)}, [], 20 * budget.GIB, table)
    use = {"trino": int(gib * budget.GIB)}
    assert verdict in demo_m1.memory_report(use, use, rendered)[-1]


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
@pytest.mark.parametrize("orders", ["1; echo INJECTED", "abc", "-1"])
def test_make_demo_rejects_unsafe_orders(orders):
    r = subprocess.run(["make", "-n", "demo-m1", f"ORDERS={orders}"], cwd=ROOT, capture_output=True, text=True)
    assert 'case "$ORDERS"' in r.stdout and "INJECTED\n" not in r.stdout
    r = subprocess.run(["make", "demo-m1", f"ORDERS={orders}"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "invalid ORDERS" in r.stdout
