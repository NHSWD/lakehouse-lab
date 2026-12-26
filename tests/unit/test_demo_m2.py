"""The judging logic of `make demo-m2` (tests/e2e/demo_m2.py); no Docker."""

import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from scripts import budget
from tests.e2e import demo_m2, stack, verify_m2

ROOT = Path(__file__).resolve().parents[2]


def measured(**over):
    rows = [["paid", "2", "3.00"]]
    orders = {
        "manifest": {"rows_written": 13, "duplicates_injected": 2, "invalid_injected": 1},
        "landing_rows": 13,
        "bronze_rows": 13,
        "silver_rows": 10,
        "silver_distinct": 10,
        "valid_rows": 10,
        "diff": {"source_orders": 10, "differing": 0, "first": ""},
    }
    items = {k: v for k, v in orders.items() if k != "diff"}
    shop = {
        "manifest": {"rows_written": 12, "duplicates_injected": 0, "invalid_injected": 2},
        "landing_rows": 12,
        "bronze_rows": 12,
        "silver_rows": 10,
        "diff": {"expected": 10, "rows": 10, "differing": 0, "first": ""},
    }
    base = {
        "sources": {"orders": orders, "order_items": items, "customers": shop, "products": shop},
        "clickstream": {
            "events": 5,
            "deliveries": 2,
            "bronze_rows": 10,
            "bronze_distinct": 5,
            "silver_rows": 5,
            "silver_distinct": 5,
            "first": "E000000001",
            "last": "E000000005",
        },
        "dim_customer": {"versions": 12, "customers": 10, "current": 10, "with_history": 2, "silver_customers": 10},
        "gold_rows": {"dim_product": 3, "dim_date": 3, "fct_order_items": 9, "fct_page_views": 4},
        "parity": {"orders_by_status": {"trino": rows, "duckdb": [list(r) for r in rows]}},
    }
    return base | over


def failed(checks):
    return [name for name, ok, _ in checks if not ok]


def with_source(name, **over):
    m = measured()
    m["sources"][name] = m["sources"][name] | over
    return m


def with_part(part, **over):
    m = measured()
    m[part] = m[part] | over
    return m


def test_reconcile_passes_on_a_clean_load():
    assert failed(demo_m2.reconcile(measured())) == []


def test_reconcile_catches_silver_dropping_valid_rows():
    got = failed(demo_m2.reconcile(with_source("orders", silver_rows=9, silver_distinct=9)))
    assert got == ["orders: silver = rows_written - duplicates - invalid"]


def test_reconcile_catches_stale_bronze_rows():
    assert failed(demo_m2.reconcile(with_source("order_items", bronze_rows=99))) == ["order_items: bronze = landing"]


def test_reconcile_catches_a_stale_customer_version():
    diff = {"expected": 10, "rows": 10, "differing": 1, "first": "C000001: expected x, silver y"}
    assert failed(demo_m2.reconcile(with_source("customers", diff=diff))) == [
        "customers: silver = one latest valid row per key"
    ]


def test_reconcile_counts_only_the_deliveries_added_to_bronze():
    rows = measured()["clickstream"]["bronze_rows"]
    again = {"bronze_rows": rows * 2, "earlier_rows": rows}
    assert failed(demo_m2.reconcile(with_part("clickstream", **again))) == []
    lost = again | {"bronze_rows": rows * 2 - 1}
    assert failed(demo_m2.reconcile(with_part("clickstream", **lost))) == [
        "clickstream: bronze keeps every delivery (at-least-once)"
    ]


@pytest.mark.parametrize(
    ("over", "name"),
    [
        ({"bronze_distinct": 4}, "clickstream: every produced event is in bronze"),
        ({"bronze_rows": 5}, "clickstream: bronze keeps every delivery (at-least-once)"),
        ({"silver_rows": 10}, "clickstream: silver = bronze minus duplicates"),
        ({"last": "E000000004"}, "clickstream: silver = bronze minus duplicates"),
    ],
)
def test_reconcile_catches_clickstream_loss_and_duplicates(over, name):
    assert failed(demo_m2.reconcile(with_part("clickstream", **over))) == [name]


@pytest.mark.parametrize(
    ("over", "name"),
    [
        ({"with_history": 0}, "dim_customer: a customer has two versions after two simulated days"),
        ({"current": 11}, "dim_customer: one current version per silver customer"),
    ],
)
def test_reconcile_catches_a_dim_customer_without_history(over, name):
    assert failed(demo_m2.reconcile(with_part("dim_customer", **over))) == [name]


@pytest.mark.parametrize("duckdb", [[["paid", "2", "3.01"]], []])
def test_reconcile_catches_engine_differences(duckdb):
    parity = {"orders_by_status": {"trino": [["paid", "2", "3.00"]], "duckdb": duckdb}}
    assert failed(demo_m2.reconcile(measured(parity=parity))) == ["Trino = DuckDB: orders_by_status"]


def tables(files, snapshots, rows=10):
    return {
        "tables": {"bronze.orders": {"rows": rows, "files": files, "snapshots": snapshots}},
        "queries": {"q": [["1"]]},
    }


def test_maintenance_checks():
    assert failed(demo_m2.maintenance_checks(tables(9, 4), tables(1, 1))) == []
    assert failed(demo_m2.maintenance_checks(tables(9, 4), tables(9, 1))) == [
        "maintenance lowered the file count of a fragmented table"
    ]
    assert failed(demo_m2.maintenance_checks(tables(9, 4), tables(1, 4))) == ["maintenance expired snapshots"]
    assert failed(demo_m2.maintenance_checks(tables(9, 4), tables(1, 1, rows=9))) == [
        "row counts unchanged by maintenance"
    ]
    changed = tables(1, 1) | {"queries": {"q": [["2"]]}}
    assert failed(demo_m2.maintenance_checks(tables(9, 4), changed)) == ["query results unchanged by maintenance"]


@pytest.mark.parametrize(
    ("res", "ok"),
    [
        ({"exit": 1, "loud": True, "restored": True}, True),
        ({"exit": 0, "loud": False, "restored": True}, False),  # the load did not notice
        ({"exit": 1, "loud": False, "restored": True}, False),  # failed for another reason
        ({"exit": 1, "loud": True, "restored": False}, False),  # left the manifest damaged
    ],
)
def test_drop_check(res, ok):
    assert demo_m2.drop_check(res | {"dropped": "orders/x.csv"})[1] is ok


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
    rows, source = verify_m2.read_landing(LANDING, 2)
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
    diff = verify_m2.silver_diff(verify_m2.read_landing(LANDING, 2)[1], silver)
    assert diff["differing"] == differing and bool(diff["first"]) == bool(differing)
    name = "orders: silver amount and status = source rows"
    checks = demo_m2.reconcile(with_source("orders", diff=diff | {"source_orders": 10}))
    assert failed(checks) == ([name] if differing else [])


RELATIONSHIPS = [p + "_x__ref_dim__" for p in demo_m2.RELATIONSHIP_PREFIXES]


def nodes(run_id="r1", status="SUCCEEDED", without=()):
    checks = [
        {"name": name, "executionForLatestMaterialization": {"runId": run_id, "status": status}}
        for name in sorted((demo_m2.EXPECTED_TESTS | set(RELATIONSHIPS)) - set(without))
    ]
    return [
        {
            "assetKey": {"path": key.split("/")},
            "dependencyKeys": [{"path": d.split("/")} for d in deps],
            "assetMaterializations": [{"runId": run_id}],
            "assetChecksOrError": {"checks": checks if key == "gold/dim_customer" else []},
        }
        for key, deps in demo_m2.GRAPH.items()
    ]


def test_dagster_checks():
    assert failed(demo_m2.dagster_checks(nodes(), "r1")) == []
    assert len(failed(demo_m2.dagster_checks(nodes(run_id="older"), "r1"))) == 2
    assert failed(demo_m2.dagster_checks(nodes(status="FAILED"), "r1")) == ["dbt tests (asset checks) passed"]


@pytest.mark.parametrize(
    "name", ["unique_dim_customer_dbt_scd_id", "assert_dim_customer_windows_do_not_overlap", RELATIONSHIPS[0]]
)
def test_demo_fails_when_an_expected_dbt_test_is_missing(name):
    checks = demo_m2.dagster_checks(nodes(without=[name]), "r1")
    assert failed(checks) == ["every expected dbt test is present"]
    assert name.split("_x__")[0] in next(detail for _, ok, detail in checks if not ok)


def test_parse_size():
    assert stack.parse_size("1.5GiB") == 3 * 2**29
    assert stack.parse_size("812KiB") == 812 * 2**10
    assert stack.parse_size("0B") == 0


@pytest.mark.parametrize(("gib", "verdict"), [(6.5, "| within |"), (8.5, "OVER by more than 15%")])
def test_memory_report_flags_more_than_15_percent_over(gib, verdict):
    table = budget.load_table()  # core budget: 7.125 GiB
    rendered = budget.Report(["core"], {"trino": ("core", 8 * budget.GIB, 1)}, [], 20 * budget.GIB, table)
    use = {"trino": int(gib * budget.GIB)}
    assert verdict in "\n".join(demo_m2.memory_report(use, use, rendered))


def test_memory_report_ignores_containers_outside_the_demo_budget():
    """#166: governance containers (opensearch, oauth2-proxy-*) are running but not in the etl budget."""
    table = budget.load_table()
    rendered = budget.Report(["core"], {"trino": ("core", 8 * budget.GIB, 1)}, [], 20 * budget.GIB, table)
    use = {"trino": 2 * budget.GIB, "opensearch": budget.GIB, "oauth2-proxy-dagster": 1}
    text = "\n".join(demo_m2.memory_report(use, use, rendered))
    assert "| core | 2.00 |" in text and "opensearch" not in text


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
@pytest.mark.parametrize("orders", ["1; echo INJECTED", "abc", "-1"])
def test_make_demo_rejects_unsafe_orders(orders):
    r = subprocess.run(["make", "-n", "demo-m1", f"ORDERS={orders}"], cwd=ROOT, capture_output=True, text=True)
    assert 'case "$ORDERS"' in r.stdout and "INJECTED\n" not in r.stdout
    r = subprocess.run(["make", "demo-m1", f"ORDERS={orders}"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "invalid ORDERS" in r.stdout


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_demo_m1_is_an_alias_of_demo_m2():
    r = subprocess.run(["make", "-n", "demo-m1", "ORDERS=1000"], cwd=ROOT, capture_output=True, text=True)
    assert "tests.e2e.demo_m2" in r.stdout and "demo_m1" not in r.stdout


def test_count_rows_skips_headers():
    assert verify_m2.count_rows(["a,b\n1,2\n3,4\n", "a,b\n5,6\n"]) == 3


def test_manifest_without_its_last_file_stays_consistent():
    manifest = {"files": [{"key": "a", "rows": 2}, {"key": "b", "rows": 3}], "rows_written": 5}
    assert verify_m2.drop_last_file(manifest) == {"files": [{"key": "a", "rows": 2}], "rows_written": 2}


def test_rows_diff_compares_the_latest_valid_versions():
    expected = verify_m2.expected_customers(
        [
            {"customer_id": "C1", "name": "A", "email": "a@x.org", "phone": "1", "address": "x"},
            {"customer_id": "C2", "name": None, "email": "b@x.org", "phone": "1", "address": "x"},
            {"customer_id": "C3", "name": "C", "email": "not-an-email", "phone": "1", "address": "x"},
        ]
    )
    assert list(expected) == ["C1"]
    assert verify_m2.rows_diff(expected, [("C1", "A", "a@x.org", "1", "x")])["differing"] == 0
    assert verify_m2.rows_diff(expected, [("C1", "A", "new@x.org", "1", "x")])["differing"] == 1
    assert verify_m2.rows_diff(expected, [])["differing"] == 1
    assert (
        verify_m2.rows_diff(expected, [("C1", "A", "a@x.org", "1", "x"), ("C9", "Z", "z@x.org", "1", "x")])["differing"]
        == 1
    )


def test_expected_products_are_the_valid_ones():
    got = verify_m2.expected_products(
        [
            {"product_id": "P1", "name": "Pan", "category": "kitchen", "price": 9.5},
            {"product_id": "P2", "name": "Mug", "category": "kitchen", "price": -3.0},
            {"product_id": "P3", "name": None, "category": "kitchen", "price": 3.0},
        ]
    )
    assert got == {"P1": ("Pan", "kitchen", Decimal("9.50"))}


def test_a_skipped_check_is_never_reported_as_passed():
    checks = [("a", True, ""), ("b", None, "skipped"), ("c", False, "")]
    assert [demo_m2.result(ok) for _, ok, _ in checks] == ["PASS", "SKIP", "FAIL"]
    assert demo_m2.failures(checks) == ["c"]
    assert "1 check(s) skipped, not passed" in demo_m2.passed("demo-m3", checks[:2], "r.md")


def test_cluster_budget_judges_the_pod_limits_of_the_demo_profiles(monkeypatch):
    limits = {"trino": budget.GIB, "keycloak": budget.GIB, "unknown": 1}
    monkeypatch.setattr(demo_m2, "on_stack", lambda method: limits)
    report = demo_m2.cluster_budget(["core", "etl"])
    assert report.ok and report.total == budget.GIB
    assert report.per_service == {"trino": ("core", budget.GIB, 1)}
