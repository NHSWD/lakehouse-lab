import csv
import io
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from ingestion import shop
from ingestion.landing import S3_ENV, LocalSink, S3Sink, manifest_key, verify_landing
from ingestion.orders import (
    COLUMNS,
    ENTITY_COLUMNS,
    ITEM_COLUMNS,
    MANIFEST_KEY,
    Config,
    generate,
    write_orders,
)

ROOT = Path(__file__).resolve().parents[2]
ENTITIES = tuple(ENTITY_COLUMNS)


def read_all(root: Path, entity: str = "orders"):
    rows = []
    for f in sorted(root.glob(f"{entity}/dt=*/*.csv")):
        rows += [{**r, "dt": f.parent.name[3:]} for r in csv.DictReader(io.StringIO(f.read_text()))]
    return rows


def snapshot(root: Path):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def valid_order(r):
    return bool(
        r["customer_id"]
        and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", r["order_ts"])
        and r["status"] != "unknown"
        and not r["amount"].startswith("-")
    )


def valid_item(r):
    return bool(r["product_id"] and int(r["quantity"]) > 0 and not r["unit_price"].startswith("-"))


def unique_valid(rows, key, is_valid):
    return {r[key]: r for r in rows if is_valid(r)}


def test_deterministic_for_seed(tmp_path):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    write_orders(Config(seed=7, orders=500, day=2), LocalSink(a))
    write_orders(Config(seed=7, orders=500, day=2), LocalSink(b))
    write_orders(Config(seed=8, orders=500, day=2), LocalSink(c))
    assert snapshot(a) == snapshot(b)
    assert snapshot(a) != snapshot(c)


def test_scale_knob_and_default_volumes():
    orders, items = generate(Config())
    assert orders.valid == 10_000 and 28_500 <= items.valid <= 31_500
    assert (shop.CUSTOMERS, shop.PRODUCTS) == (2_000, 500)
    assert generate(Config(orders=2000))[0].valid == 2000
    with pytest.raises(ValueError):
        Config(orders=1_000_001)
    with pytest.raises(ValueError):
        Config(orders=0)
    with pytest.raises(ValueError):
        Config(day=-1)


def test_manifests_match_the_injected_rows(tmp_path):
    mans = write_orders(Config(seed=1, orders=1000, duplicate_rate=0.05, invalid_rate=0.03), LocalSink(tmp_path))
    assert mans["orders"]["duplicates_injected"] == 50 and mans["orders"]["invalid_injected"] == 30
    for entity, key, is_valid in (("orders", "order_id", valid_order), ("order_items", "order_item_id", valid_item)):
        man = json.loads((tmp_path / manifest_key(entity)).read_text())
        assert man == mans[entity]
        rows = read_all(tmp_path, entity)
        assert len(rows) == man["rows_written"] == sum(f["rows"] for f in man["files"])
        good = [r for r in rows if is_valid(r)]
        ids = {r[key] for r in good}
        assert len(rows) - len(good) == man["invalid_injected"] > 0
        assert len(good) - len(ids) == man["duplicates_injected"] > 0
        assert len(ids) == man["valid_rows"]
        assert sum(man["invalid_by_kind"].values()) == man["invalid_injected"]
        assert not {r[key] for r in rows if not is_valid(r)} & ids
        assert verify_landing(LocalSink(tmp_path), entity) == man


def test_referential_integrity_and_amounts_over_two_days(tmp_path):
    cfg = Config(orders=600, days=3, day=2)
    write_orders(cfg, LocalSink(tmp_path))
    orders = unique_valid(read_all(tmp_path), "order_id", valid_order)
    items = unique_valid(read_all(tmp_path, "order_items"), "order_item_id", valid_item)
    shop_cfg = shop.ShopConfig(history_days=3)
    customers = {c["customer_id"] for c in shop.customers(shop_cfg)[: shop.CUSTOMERS]}
    assert {o["customer_id"] for o in orders.values()} <= customers
    totals: Counter = Counter()
    for item in items.values():
        order = orders[item["order_id"]]
        assert item["dt"] == order["dt"] == order["order_ts"][:10]
        day = max(0, (date.fromisoformat(order["dt"]) - date(2026, 1, 3)).days)
        assert (
            round(float(item["unit_price"]) * 100) == shop.price_cents(shop_cfg, day)[int(item["product_id"][1:]) - 1]
        )
        totals[item["order_id"]] += int(item["quantity"]) * Decimal(item["unit_price"])
    assert totals == {oid: Decimal(o["amount"]) for oid, o in orders.items()}
    assert {o["dt"] for o in orders.values()} == {f"2026-01-0{d}" for d in range(1, 6)}


def test_hive_paths_and_headers(tmp_path):
    write_orders(Config(orders=300, days=3, start_date=date(2026, 3, 1), rows_per_file=50), LocalSink(tmp_path))
    for entity, columns in (("orders", COLUMNS), ("order_items", ITEM_COLUMNS)):
        files = sorted(tmp_path.glob(f"{entity}/dt=*/*.csv"))
        assert files
        for f in files:
            assert re.fullmatch(r"dt=2026-03-0[123]", f.parent.name)
            assert re.fullmatch(rf"{entity}-\d{{5}}\.csv", f.name)
            assert f.read_text().splitlines()[0] == ",".join(columns)
        assert len(list(tmp_path.glob(f"{entity}/dt=2026-03-01/*.csv"))) > 1  # rows_per_file splits files
        assert not list(tmp_path.glob(f"{entity}/**/manifest.json"))  # manifest outside the read prefix


class FakeS3:
    """The S3 calls the sink makes, over a dict. Like SeaweedFS, `put_object` would accept any bucket name."""

    def __init__(self, *buckets: str) -> None:
        self.buckets = set(buckets)
        self.objects: dict[tuple[str, str], bytes] = {}
        self.written: list[tuple[str, str]] = []

    def head_bucket(self, Bucket):
        if Bucket not in self.buckets:
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")

    def put_object(self, Bucket, Key, Body):
        self.written.append((Bucket, Key))
        self.objects[Bucket, Key] = Body

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Bucket, Key])}


S3_VARS = dict.fromkeys(S3_ENV, "x")


def s3_sink(client):
    return S3Sink({"S3_BUCKET_LANDING": "b"}, client=client)


def test_s3_sink_writes_data_first_and_manifests_last():
    client = FakeS3("b")
    write_orders(Config(orders=50, days=2), s3_sink(client))
    assert {bucket for bucket, _ in client.written} == {"b"}
    keys = [key for _, key in client.written]
    assert keys[-2:] == [manifest_key(e) for e in ENTITIES]
    assert all(re.fullmatch(r"(orders|order_items)/dt=\d{4}-\d\d-\d\d/\1-\d{5}\.csv", k) for k in keys[:-2])


def test_rerun_of_the_same_input_writes_nothing():
    client = FakeS3("b")
    first = write_orders(Config(orders=200, days=4, day=1), s3_sink(client))
    client.written.clear()
    assert write_orders(Config(orders=200, days=4, day=1), s3_sink(client)) == first
    assert write_orders(Config(orders=200, days=4), s3_sink(client)) == first  # an earlier day never shrinks it
    assert client.written == []


def test_a_new_day_only_adds_files_and_extends_the_cumulative_manifests(tmp_path):
    sink = LocalSink(tmp_path)
    before = write_orders(Config(orders=300, days=3), sink)
    files = snapshot(tmp_path)
    after = write_orders(Config(orders=300, days=3, day=2), sink)
    now = snapshot(tmp_path)
    assert all(now[k] == v for k, v in files.items() if not k.startswith("_manifests/"))
    for entity in ENTITIES:
        old, new = before[entity], after[entity]
        assert new["files"][: len(old["files"])] == old["files"]
        assert {f["key"].split("/")[1] for f in new["files"][len(old["files"]) :]} == {"dt=2026-01-04", "dt=2026-01-05"}
        assert new["rows_written"] > old["rows_written"] and new["valid_rows"] > old["valid_rows"]
        assert new["duplicates_injected"] > old["duplicates_injected"]
        assert verify_landing(sink, entity)["rows_written"] == len(read_all(tmp_path, entity))


def test_landing_the_days_one_by_one_equals_landing_them_at_once(tmp_path):
    for day in (0, 1, 2):
        write_orders(Config(orders=300, days=3, day=day), LocalSink(tmp_path / "a"))
    write_orders(Config(orders=300, days=3, day=2), LocalSink(tmp_path / "b"))
    assert snapshot(tmp_path / "a") == snapshot(tmp_path / "b")


@pytest.mark.parametrize("change", [{"orders": 201}, {"seed": 1}, {"days": 5}, {"start_date": date(2027, 1, 1)}])
def test_other_settings_on_a_used_bucket_fail_before_any_write(tmp_path, change):
    base = {"orders": 200, "days": 4}
    write_orders(Config(**base), LocalSink(tmp_path))
    files = snapshot(tmp_path)
    with pytest.raises(ValueError, match="make reset CONFIRM=yes"):
        write_orders(Config(**{**base, **change}, day=1), LocalSink(tmp_path))
    assert snapshot(tmp_path) == files


def test_a_key_with_other_content_fails_before_any_write(tmp_path):
    man = write_orders(Config(orders=100, days=2), LocalSink(tmp_path))["order_items"]
    (tmp_path / man["files"][-1]["key"]).write_text("changed\n")
    files = snapshot(tmp_path)
    with pytest.raises(ValueError, match="different content"):
        write_orders(Config(orders=100, days=2, day=1), LocalSink(tmp_path))
    assert snapshot(tmp_path) == files


def test_a_manifest_of_the_m1_generator_asks_for_a_reset(tmp_path):
    sink = LocalSink(tmp_path)
    sink.put(MANIFEST_KEY, json.dumps({"files": [], "rows_written": 0}).encode())
    with pytest.raises(ValueError, match="M1 generator.*make reset"):
        write_orders(Config(orders=50), sink)


def test_a_run_interrupted_before_the_manifest_is_completed_and_nothing_else_is_touched(tmp_path):
    sink = LocalSink(tmp_path)
    mans = write_orders(Config(orders=100, days=2), sink)
    complete = snapshot(tmp_path)
    (tmp_path / manifest_key("order_items")).unlink()
    (tmp_path / mans["orders"]["files"][0]["key"]).unlink()
    (tmp_path / "orders" / "notes.txt").write_text("mine")
    write_orders(Config(orders=100, days=2), sink)
    assert snapshot(tmp_path) == complete | {"orders/notes.txt": b"mine"}


def test_missing_bucket_fails_before_any_write():
    client = FakeS3("landing")
    with pytest.raises(RuntimeError, match="'b'.*does not create buckets"):
        write_orders(Config(orders=50), s3_sink(client))
    assert client.written == []


@pytest.mark.parametrize("name", S3_ENV)
def test_s3_sink_names_the_missing_variable(name):
    with pytest.raises(ValueError, match=name):
        S3Sink({**S3_VARS, name: ""})


def test_cli_exits_non_zero_without_settings_and_local_out_needs_none(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("S3_")}
    cli = [sys.executable, "-m", "ingestion", "--orders", "20"]
    s3 = subprocess.run(cli, cwd=ROOT, env=env, capture_output=True, text=True)
    assert s3.returncode != 0 and all(name in s3.stderr for name in S3_ENV)
    subprocess.run([*cli, "--day", "1", "--out", str(tmp_path)], cwd=ROOT, env=env, check=True, capture_output=True)
    assert all((tmp_path / manifest_key(e)).exists() for e in ENTITIES)


def test_verify_landing_rejects_a_changed_file(tmp_path):
    man = write_orders(Config(orders=50, days=2), LocalSink(tmp_path))["orders"]
    with (tmp_path / man["files"][0]["key"]).open("a") as f:
        f.write("extra\n")
    with pytest.raises(ValueError, match="checksum"):
        verify_landing(LocalSink(tmp_path), "orders")
