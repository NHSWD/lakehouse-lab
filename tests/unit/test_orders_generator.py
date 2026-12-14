import csv
import io
import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from ingestion.orders import (
    COLUMNS,
    MANIFEST_KEY,
    S3_ENV,
    Config,
    LocalSink,
    S3Sink,
    generate,
    verify_landing,
    write_orders,
)

ROOT = Path(__file__).resolve().parents[2]


def read_all(root: Path):
    rows = []
    for f in sorted(root.glob("orders/dt=*/*.csv")):
        rows += [(f, r) for r in csv.DictReader(io.StringIO(f.read_text()))]
    return rows


def snapshot(root: Path):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_deterministic_for_seed(tmp_path):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    write_orders(Config(seed=7, orders=500), LocalSink(a))
    write_orders(Config(seed=7, orders=500), LocalSink(b))
    write_orders(Config(seed=8, orders=500), LocalSink(c))
    assert snapshot(a) == snapshot(b)
    assert snapshot(a) != snapshot(c)


def test_scale_knob_and_default():
    assert Config().orders == 10_000
    _, man = generate(Config(orders=2000))
    assert man.valid_orders == 2000
    assert man.rows_written == 2000 + man.duplicates_injected + man.invalid_injected
    with pytest.raises(ValueError):
        Config(orders=1_000_001)
    with pytest.raises(ValueError):
        Config(orders=0)


def test_manifest_matches_injected_rows(tmp_path):
    man = write_orders(Config(seed=1, orders=1000, duplicate_rate=0.05, invalid_rate=0.03), LocalSink(tmp_path))
    rows = [r for _, r in read_all(tmp_path)]
    assert len(rows) == man.rows_written
    assert man.duplicates_injected == 50 and man.invalid_injected == 30
    assert sum(man.invalid_by_kind.values()) == 30
    ids = [r["order_id"] for r in rows]
    assert len(ids) - len(set(ids)) == man.duplicates_injected
    bad = [
        r
        for r in rows
        if not r["customer_id"]
        or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", r["order_ts"])
        or r["status"] == "unknown"
        or r["amount"].startswith("-")
    ]
    assert len(bad) == man.invalid_injected
    on_disk = json.loads((tmp_path / MANIFEST_KEY).read_text())
    assert on_disk["rows_written"] == man.rows_written
    assert on_disk["duplicates_injected"] == 50 and on_disk["invalid_injected"] == 30
    assert sum(f["rows"] for f in on_disk["files"]) == man.rows_written


def test_hive_paths_and_header(tmp_path):
    write_orders(Config(orders=300, days=3, start_date=date(2026, 3, 1), rows_per_file=50), LocalSink(tmp_path))
    files = sorted(tmp_path.glob("orders/dt=*/*.csv"))
    assert files
    for f in files:
        assert re.fullmatch(r"dt=2026-03-0[123]", f.parent.name)
        assert re.fullmatch(r"orders-\d{5}\.csv", f.name)
        assert f.read_text().splitlines()[0] == ",".join(COLUMNS)
    assert len(list(tmp_path.glob("orders/dt=2026-03-01/*.csv"))) > 1  # rows_per_file splits files
    assert not list(tmp_path.glob("orders/**/manifest.json"))  # manifest outside the read prefix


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
        return {"Body": io.BytesIO(self.objects[Bucket, Key])}

    def delete_object(self, Bucket, Key):
        self.objects.pop((Bucket, Key), None)

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        objects = self.objects

        class Pages:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k} for b, k in sorted(objects) if b == Bucket and k.startswith(Prefix)]}]

        return Pages()


S3_VARS = dict.fromkeys(S3_ENV, "x")


def test_s3_sink_writes_to_the_bucket_named_in_the_environment():
    client = FakeS3("qa-land")
    write_orders(Config(orders=50, days=2), S3Sink({"S3_BUCKET_LANDING": "qa-land"}, client=client))
    assert {bucket for bucket, _ in client.written} == {"qa-land"}
    keys = [key for _, key in client.written]
    assert keys[-1] == MANIFEST_KEY
    assert all(re.fullmatch(r"orders/dt=\d{4}-\d\d-\d\d/orders-\d{5}\.csv", k) for k in keys[:-1])


def test_missing_bucket_fails_before_any_write():
    client = FakeS3("landing")
    with pytest.raises(RuntimeError, match="qa-land.*does not create buckets"):
        write_orders(Config(orders=50), S3Sink({"S3_BUCKET_LANDING": "qa-land"}, client=client))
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
    subprocess.run([*cli, "--out", str(tmp_path)], cwd=ROOT, env=env, check=True, capture_output=True)
    assert (tmp_path / MANIFEST_KEY).exists()


def test_rerun_removes_only_the_stale_files_of_the_generator(tmp_path):
    client = FakeS3("b")
    client.objects["b", "orders/keep.txt"] = client.objects["b", "other/x.csv"] = b"mine"
    keep = tmp_path / "orders" / "dt=2026-01-01" / "notes.csv"
    keep.parent.mkdir(parents=True)
    keep.write_text("mine")
    for sink in (S3Sink({"S3_BUCKET_LANDING": "b"}, client=client), LocalSink(tmp_path)):
        write_orders(Config(orders=200, days=5), sink)
        man = write_orders(Config(orders=200, days=2), sink)
        assert verify_landing(sink)["rows_written"] == man.rows_written
    landed = {f["key"] for f in man.files}
    assert {k for _, k in client.objects} == landed | {MANIFEST_KEY, "orders/keep.txt", "other/x.csv"}
    assert set(snapshot(tmp_path)) == landed | {MANIFEST_KEY, "orders/dt=2026-01-01/notes.csv"}


def test_verify_landing_rejects_a_changed_file(tmp_path):
    man = write_orders(Config(orders=50, days=2), LocalSink(tmp_path))
    with (tmp_path / man.files[0]["key"]).open("a") as f:
        f.write("extra\n")
    with pytest.raises(ValueError, match="checksum"):
        verify_landing(LocalSink(tmp_path))
