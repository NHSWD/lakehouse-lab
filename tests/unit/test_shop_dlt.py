"""Manifest building of the dlt shop pipeline (issue #119). Files are fake; the dlt run itself is verified live by
`scripts/smoke_etl.sh` and by the demo in the PR."""

import json

import pytest

from ingestion import landing, shop, shop_dlt


def rows_of(data: bytes) -> int:
    return len(data.splitlines())


def land(sink, load_id: str, entity: str, lines: int, day="2026-12-15", file_id="ab12", completed=True):
    key = f"shop/{entity}/dt={day}/{load_id}.{file_id}.parquet"
    sink.put(key, b"\n".join(b"row" for _ in range(lines)))
    if completed:
        sink.put(f"shop/_dlt_loads/shop__{load_id}.jsonl", b"{}")
    return key


def sync(sink):
    return shop_dlt.sync_manifests(sink, rows_of)


def test_first_load_builds_both_manifests_with_the_injected_counts(tmp_path):
    sink = landing.LocalSink(tmp_path)
    land(sink, "1.1", "customers", 3)
    land(sink, "1.1", "products", 2, file_id="cd34", completed=False)
    man = sync(sink)
    assert man["customers"]["rows_written"] == 3 and man["products"]["rows_written"] == 2
    assert man["customers"]["load_ids"] == ["1.1"]
    assert man["customers"]["invalid_injected"] == sum(shop.injected("customers").values())
    assert man["products"]["invalid_injected"] == sum(shop.injected("products").values())
    on_disk = landing.verify_landing(sink, "customers")  # checksums and row totals hold
    assert on_disk["files"][0]["key"] == "shop/customers/dt=2026-12-15/1.1.ab12.parquet"


def test_nothing_landed_writes_no_manifest(tmp_path):
    sink = landing.LocalSink(tmp_path)
    sink.put("shop/_dlt_loads/shop__1.1.jsonl", b"{}")  # a load that found no changes
    assert sync(sink)["customers"]["files"] == []
    assert sink.find(landing.manifest_key("customers")) is None


def test_rerun_is_a_noop_and_a_later_load_extends_the_manifest(tmp_path):
    sink = landing.LocalSink(tmp_path)
    land(sink, "1.1", "customers", 3)
    first = sync(sink)
    before = sink.get(landing.manifest_key("customers"))
    sync(sink)
    assert sink.get(landing.manifest_key("customers")) == before
    land(sink, "2.2", "customers", 1, day="2026-12-16")
    second = sync(sink)["customers"]
    assert [f["rows"] for f in second["files"]] == [3, 1]
    assert second["files"][0] == first["customers"]["files"][0]
    assert second["rows_written"] == 4 and second["load_ids"] == ["1.1", "2.2"]


def test_a_load_that_crashed_before_its_manifest_is_added_by_the_next_sync(tmp_path):
    sink = landing.LocalSink(tmp_path)
    land(sink, "1.1", "customers", 3)
    # the data and the dlt load record exist, the manifest was never written
    assert sink.find(landing.manifest_key("customers")) is None
    assert sync(sink)["customers"]["load_ids"] == ["1.1"]


def test_a_file_without_a_load_record_is_not_listed(tmp_path):
    sink = landing.LocalSink(tmp_path)
    land(sink, "1.1", "customers", 3)
    land(sink, "2.2", "customers", 5, completed=False)  # a load still running or failed
    assert [f["rows"] for f in sync(sink)["customers"]["files"]] == [3]


def test_a_file_removed_from_a_recorded_load_is_not_re_added(tmp_path):
    sink = landing.LocalSink(tmp_path)
    key = land(sink, "1.1", "customers", 3)
    sync(sink)
    (tmp_path / key).unlink()
    man = sync(sink)["customers"]
    assert [f["key"] for f in man["files"]] == [key]  # still listed; verify_landing is what fails loudly
    with pytest.raises(FileNotFoundError):
        landing.verify_landing(sink, "customers")


def test_dlt_internal_folders_and_other_files_are_never_listed(tmp_path):
    sink = landing.LocalSink(tmp_path)
    land(sink, "1.1", "customers", 3)
    sink.put("shop/init/1.1.zz.parquet", b"x")
    sink.put("shop/customers/dt=2026-12-15/1.1.ab12.parquet.tmp", b"x")
    sink.put("shop/_dlt_pipeline_state/shop__1.1__hash.jsonl", b"{}")
    man = sync(sink)
    assert len(man["customers"]["files"]) == 1
    assert man["products"]["files"] == []
    assert json.loads(sink.get(landing.manifest_key("customers")))["rows_written"] == 3


def test_the_layout_gives_the_adr_path():
    assert shop_dlt.LAYOUT == "{table_name}/dt={YYYY}-{MM}-{DD}/{load_id}.{file_id}.{ext}"
    assert shop_dlt.LOADER_FILE_FORMAT == "parquet"


def test_pipeline_needs_every_landing_setting():
    pytest.importorskip("dlt")
    env = dict.fromkeys(landing.S3_ENV, "x")
    for name in landing.S3_ENV:
        with pytest.raises(ValueError, match=name):
            shop_dlt.pipeline({**env, name: ""})
