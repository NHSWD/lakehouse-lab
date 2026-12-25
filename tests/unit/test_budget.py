"""The budget table (scripts/budget.py) and the static guard (`scripts/k8s.py budget`, ADR-0010 s7)."""

import tomllib
from pathlib import Path

import pytest

from scripts import budget as b
from scripts import k8s

ROOT = Path(__file__).resolve().parents[2]
BUDGETS = tomllib.loads((ROOT / "deploy" / "budgets.toml").read_text())


def test_the_table_has_no_compose_limit_and_lists_every_profile():
    assert "limit_gib" not in BUDGETS.get("budget", {}) and "budget" not in BUDGETS
    assert set(b.load_table().profiles) == set(k8s.SUPPORTED)


def test_every_combination_fits_the_node(capsys):
    assert k8s.main(["budget"]) == 0
    out = capsys.readouterr().out
    assert out.count("[ok]") == len(BUDGETS["combination"]) and "FAIL" not in out


def test_the_all_profiles_combination_is_checked():
    every = list(k8s.SUPPORTED)
    assert any(k8s.normalize_profiles(",".join(c["profiles"])) == every for c in BUDGETS["combination"])


def test_a_combination_over_the_node_fails_the_check(capsys):
    over = {**BUDGETS, "k8s": {**BUDGETS["k8s"], "mem_total_gib": 13}}
    rows = k8s.budget_static(over)
    assert not all(ok for _, ok, _ in rows) and any(ok for _, ok, _ in rows)


def test_an_unknown_profile_in_a_combination_is_refused():
    bad = {**BUDGETS, "combination": [{"name": "x", "profiles": ["core", "nope"]}]}
    with pytest.raises(k8s.Refused):
        k8s.budget_static(bad)


def test_report_sums_limits_and_compares_with_the_quota():
    table = b.load_table()
    r = b.Report(["core"], {"trino": ("core", 2 * b.GIB, 2)}, [], 6 * b.GIB, table)
    assert r.total == 4 * b.GIB and r.per_profile == {"core": 4 * b.GIB} and r.ok
    assert not b.Report(["core"], {"trino": ("core", 7 * b.GIB, 1)}, [], 6 * b.GIB, table).ok


def test_malformed_table_is_a_usage_error(tmp_path):
    f = tmp_path / "b.toml"
    f.write_text("[profiles]\ncore = 'x'\n")
    with pytest.raises(b.UsageError):
        b.load_table(f)
    with pytest.raises(b.UsageError):
        b.load_table(tmp_path / "missing.toml")


def test_invalid_toml_is_a_usage_error(tmp_path):
    f = tmp_path / "b.toml"
    f.write_text("[profiles\n")
    with pytest.raises(b.UsageError, match="invalid budget table"):
        b.load_table(f)
