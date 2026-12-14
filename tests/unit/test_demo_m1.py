"""The judging logic of `make demo-m1` (tests/e2e/demo_m1.py); no Docker."""

import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from scripts import budget
from tests.e2e import demo_m1, verify_m1

ROOT = Path(__file__).resolve().parents[2]


def measured(**over):
    rows = [["paid", "2", "3.00"]]
    base = {
        "manifest": {"rows_written": 13, "duplicates_injected": 2, "invalid_injected": 1},
        "landing_rows": 13,
        "bronze_rows": 13,
        "silver_diff": {"source_orders": 10, "differing": 0, "first": ""},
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


# the source data: two valid orders (one landed twice) and one invalid row, numbered above the valid ones
LANDING = [
    "order_id,customer_id,order_ts,status,amount\n"
    "O0000000001,C000001,2026-01-01T00:00:00Z,paid,10.00\n"
    "O0000000003,C000001,2026-01-01T00:00:00Z,paid,-4.00\n",
    "order_id,customer_id,order_ts,status,amount\n"
    "O0000000002,C000002,2026-01-02T00:00:00Z,placed,20.00\n"
    "O0000000002,C000002,2026-01-02T00:00:00Z,placed,20.00\n",
]
FIRST = ("O0000000001", Decimal("10.00"), "paid")
SECOND = ("O0000000002", Decimal("20.00"), "placed")


def test_read_landing_keeps_the_valid_orders_once():
    rows, source = verify_m1.read_landing(LANDING, 2)
    assert rows == 4
    assert source == {"O0000000001": ("10.00", "paid"), "O0000000002": ("20.00", "placed")}


@pytest.mark.parametrize(
    ("silver", "differing"),
    [
        ([SECOND, FIRST], 0),
        ([("O0000000001", Decimal("10.01"), "paid"), SECOND], 1),
        ([("O0000000001", Decimal("10.00"), "shipped"), SECOND], 1),
        # amounts swapped between two orders: every total still adds up
        ([("O0000000001", Decimal("20.00"), "paid"), ("O0000000002", Decimal("10.00"), "placed")], 2),
        ([FIRST], 1),
        ([FIRST, SECOND, SECOND], 1),
    ],
)
def test_demo_fails_when_silver_differs_from_the_source(silver, differing):
    diff = verify_m1.silver_diff(verify_m1.read_landing(LANDING, 2)[1], silver)
    assert diff["differing"] == differing and bool(diff["first"]) == bool(differing)
    name = "silver amount and status = source rows"
    checks = demo_m1.reconcile(measured(silver_diff=diff | {"source_orders": 10}), 10)
    assert failed(checks) == ([name] if differing else [])


def nodes(run_id="r1", status="SUCCEEDED", without=()):
    checks = [
        {"name": name, "executionForLatestMaterialization": {"runId": run_id, "status": status}}
        for name in sorted(demo_m1.EXPECTED_TESTS - set(without))
    ]
    return [
        {
            "assetKey": {"path": key.split("/")},
            "dependencyKeys": [{"path": d.split("/")} for d in deps],
            "assetMaterializations": [{"runId": run_id}],
            "assetChecksOrError": {"checks": checks if key == "silver/orders" else []},
        }
        for key, deps in demo_m1.GRAPH.items()
    ]


def test_dagster_checks():
    assert failed(demo_m1.dagster_checks(nodes(), "r1")) == []
    assert len(failed(demo_m1.dagster_checks(nodes(run_id="older"), "r1"))) == 2
    assert failed(demo_m1.dagster_checks(nodes(status="FAILED"), "r1")) == ["dbt tests (asset checks) passed"]


@pytest.mark.parametrize("name", ["unique_orders_order_id", "assert_gold_totals_match_silver"])
def test_demo_fails_when_an_expected_dbt_test_is_missing(name):
    checks = demo_m1.dagster_checks(nodes(without=[name]), "r1")
    assert failed(checks) == ["every expected dbt test is present"]
    assert name in next(detail for _, ok, detail in checks if not ok)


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
