"""Maintenance SQL and option checks (#122); the procedures themselves run only against the live stack."""

from datetime import UTC, datetime

import pytest

from spark import maintenance as m

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def test_the_procedures_run_in_the_adr_order_and_orphans_start_as_a_dry_run():
    calls = m.statements("lakehouse", "bronze.orders", m.Options(), NOW)
    assert [name for name, _ in calls] == [
        "rewrite_data_files",
        "rewrite_manifests",
        "expire_snapshots",
        "remove_orphan_files",
    ]
    orphan = calls[-1][1]
    assert "dry_run => true" in orphan and "prefix_listing => true" in orphan
    assert "TIMESTAMP '2026-12-14 12:00:00'" in orphan  # 24 h before NOW
    assert "retain_last => 5" in calls[2][1] and "TIMESTAMP '2026-12-08 12:00:00'" in calls[2][1]


def test_orphans_younger_than_a_day_are_refused():
    with pytest.raises(SystemExit):
        m.check_options(m.Options(orphan_older_than_hours=1))


@pytest.mark.parametrize("bad", ["bronze", "bronze.orders'); DROP", "a.b.c"])
def test_table_names_are_validated(bad):
    with pytest.raises(SystemExit):
        m.check_options(m.Options(tables=(bad,)))


def test_settings_name_the_missing_variables():
    with pytest.raises(SystemExit, match="SPARK_REMOTE"):
        m.settings({"POLARIS_CATALOG": "lakehouse"})
