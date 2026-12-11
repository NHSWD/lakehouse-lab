import csv
import io
import json
import re
from datetime import date
from pathlib import Path

import pytest

from ingestion.orders import COLUMNS, MANIFEST_KEY, Config, LocalSink, S3Sink, generate, write_orders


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


def test_s3_sink_uses_bucket_and_keys():
    calls = []

    class Fake:
        def put_object(self, **kw):
            calls.append(kw)

    write_orders(Config(orders=50, days=2), S3Sink(bucket="landing", client=Fake()))
    assert {c["Bucket"] for c in calls} == {"landing"}
    keys = [c["Key"] for c in calls]
    assert keys[-1] == MANIFEST_KEY
    assert all(re.fullmatch(r"orders/dt=\d{4}-\d\d-\d\d/orders-\d{5}\.csv", k) for k in keys[:-1])


def test_s3_sink_requires_env_credentials(monkeypatch):
    monkeypatch.delenv("S3_ACCESS_KEY", raising=False)
    with pytest.raises(KeyError):
        S3Sink()
